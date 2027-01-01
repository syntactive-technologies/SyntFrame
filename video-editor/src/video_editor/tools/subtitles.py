"""SubRip (.srt) subtitles for ``add_captions``.

A subtitle file can hold well over a thousand lines. One ``drawtext`` filter
per line, as used for hand-written captions, makes every frame pass through
all of them, so a subtitle file gets a single ``drawtext`` instead. A
``sendcmd`` command file changes its text at the right moments.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import NamedTuple

from mcp.server.mcpserver.exceptions import ToolError

_MAX_FILE_BYTES = 5_000_000

_CLOCK = r"(?:(\d+):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})"
_TIMING_RE = re.compile(rf"\s*{_CLOCK}\s*-->\s*{_CLOCK}(?:\s.*)?")
# Formatting that drawtext cannot show: <i>, <font ...>, {\an8} and the like.
_TAG_RE = re.compile(r"</?(?:b|i|u|s|font)\b[^<>]*>|\{\\[^{}]*\}", re.IGNORECASE)
# The time at which the next word is said, as create_subtitles can write it.
_WORD_TIME_RE = re.compile(rf"<{_CLOCK}>")
_MARK = "\ue000"  # stands in for a word time; not a real letter
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class Cue(NamedTuple):
    start: float
    end: float
    text: str
    # Word times: (letters before the word, seconds). Spaces do not count, so
    # that wrapping the text does not change them.
    words: tuple[tuple[int, float], ...] = ()


def letters(text: str) -> int:
    """Length of *text* without spaces and line breaks."""
    return len("".join(text.split()))


def read_srt(path: Path) -> list[Cue]:
    """Every subtitle in *path*, in file order; the text may be empty."""
    if path.suffix.lower() != ".srt":
        raise ToolError(f"subtitle_file must be an .srt file, got {path.name}")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise ToolError(f"{path.name} is too large to be a subtitle file")
    return parse_srt(_decode(path.read_bytes()), path.name)


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Older files: the usual Western Windows encoding.
        return data.decode("cp1252", errors="replace")


def parse_srt(content: str, name: str) -> list[Cue]:
    lines = re.split(r"\r\n|\r|\n", content)
    timings = []
    for index, line in enumerate(lines):
        if "-->" not in line:
            continue
        match = _TIMING_RE.fullmatch(line)
        if match is None:
            raise ToolError(
                f"{name}, line {index + 1}: expected a time range like "
                f"00:00:01,000 --> 00:00:04,000, got {line.strip()[:80]!r}"
            )
        timings.append((index, match.groups()))
    if not timings:
        raise ToolError(f"{name} contains no subtitles")

    cues = []
    ends = [index for index, _ in timings[1:]] + [len(lines)]
    for (index, clock), stop in zip(timings, ends):
        # The line right above the next time range is its number, not text.
        if stop < len(lines) and lines[stop - 1].strip().isdigit():
            stop -= 1
        cues.append(Cue(
            _seconds(clock[:4]), _seconds(clock[4:]),
            *_split_words("\n".join(lines[index + 1:stop])),
        ))
    return cues


def _seconds(clock: tuple[str | None, ...]) -> float:
    hours, minutes, seconds, fraction = clock
    whole = int(hours or 0) * 3600 + int(minutes or 0) * 60 + int(seconds or 0)
    return whole + int((fraction or "0").ljust(3, "0")) / 1000


def _split_words(text: str) -> tuple[str, tuple[tuple[int, float], ...]]:
    """The text that shows, and the word times that were in it."""
    times = [_seconds(match.groups()) for match in _WORD_TIME_RE.finditer(text)]
    if not times:
        return _clean(text), ()
    marked = _clean(_WORD_TIME_RE.sub(_MARK, text.replace(_MARK, "")))
    before = marked.split(_MARK)[:-1]
    words, count = [], 0
    for part, time in zip(before, times):
        count += letters(part)
        words.append((count, time))
    return _clean(marked.replace(_MARK, "")), tuple(words)


def _clean(text: str) -> str:
    text = html.unescape(_TAG_RE.sub("", text)).replace("\xa0", " ")
    lines = (_CONTROL_RE.sub("", line).strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)


def without_overlaps(cues: list[Cue]) -> list[Cue]:
    """Split overlapping cues, so that their texts are stacked, not mixed up."""
    cues = sorted(cues, key=lambda cue: cue.start)
    result: list[Cue] = []
    group: list[Cue] = []
    for cue in cues:
        if group and cue.start >= max(other.end for other in group):
            result += _flatten(group)
            group = []
        group.append(cue)
    return result + _flatten(group)


def _flatten(group: list[Cue]) -> list[Cue]:
    if len(group) < 2:
        return group
    times = sorted({time for cue in group for time in (cue.start, cue.end)})
    result = []
    for start, end in zip(times, times[1:]):
        shown = [cue for cue in group if cue.start <= start and cue.end >= end]
        words, count = [], 0
        for cue in shown:
            words += [(count + position, time) for position, time in cue.words]
            count += letters(cue.text)
        result.append(
            Cue(start, end, "\n".join(cue.text for cue in shown), tuple(words))
        )
    return result


def spoken(cue: Cue, text: str) -> list[tuple[float, float, list[tuple[int, int, int]]]]:
    """When each word of *cue* is said, and where it is in *text*.

    *text* is the text of the cue after wrapping. A word is given as line,
    first letter and end; one that was split over lines has several of those.
    It lasts until the next word starts.
    """
    places = [
        (number, column)
        for number, line in enumerate(text.split("\n"))
        for column, letter in enumerate(line) if not letter.isspace()
    ]
    order = sorted({position for position, _ in cue.words})
    until = dict(zip(order, [*order[1:], len(places)]))
    timed = sorted(cue.words, key=lambda word: word[1])
    found = []
    for index, (position, time) in enumerate(timed):
        start = max(time, cue.start)
        end = min(timed[index + 1][1] if index + 1 < len(timed) else cue.end, cue.end)
        parts: dict[int, list[int]] = {}
        for number, column in places[position:until[position]]:
            parts.setdefault(number, []).append(column)
        if end - start > 0.0005 and parts:
            found.append((start, end, [
                (number, columns[0], columns[-1] + 1)
                for number, columns in parts.items()
            ]))
    return found


def commands(
    entries: list[tuple[float, float, dict[str, dict[str, str]]]]
) -> str:
    """The ``sendcmd`` file that shows each entry from its start to its end.

    An entry's last item holds, for every drawtext filter that it uses, the
    options that change with it. *entries* must be in order and must not overlap.
    """
    lines = []
    for index, (start, end, targets) in enumerate(entries):
        show = []
        for target, options in targets.items():
            packed = ":".join(f"{key}={_escape(value)}" for key, value in options.items())
            packed = packed.replace("'", "'\\''")
            show.append(f"{target} reinit '{packed}', {target} enable 1")
        # Hiding at the moment the next text appears could hide that text, so
        # then only the filters that it does not use are hidden.
        if index and entries[index][0] - entries[index - 1][1] <= 0.0005:
            show += [f"{t} enable 0" for t in entries[index - 1][2] if t not in targets]
        lines.append(f"{start:.3f} {', '.join(show)};\n")
        if index + 1 == len(entries) or entries[index + 1][0] - end > 0.0005:
            hide = ", ".join(f"{target} enable 0" for target in targets)
            lines.append(f"{end:.3f} {hide};\n")
    return "".join(lines)


def _escape(value: str) -> str:
    # CR on purpose: one line break in every FFmpeg version (see captions).
    return re.sub(r"([\\':])", r"\\\1", value).replace("\n", "\r")
