"""Measure text as ``drawtext`` draws it, and draw lines one by one.

FFmpeg 8.0 draws an empty box at every line break inside a ``drawtext``. Where
that happens (:func:`breaks_show`), captions and labels give each line its own
filter, placed where other versions draw it.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from pathlib import Path

from .. import config
from .common import _run_ffmpeg_or_raise
from .subtitles import commands

_RATE = 25  # frames per second while measuring
_BBOX_RE = re.compile(r"^frame:(\d+)|lavfi\.bbox\.(x1|y1|w|h)=(\d+)", re.MULTILINE)
_broken: dict[str, bool] = {}  # by FFmpeg executable


def _quote(value: str) -> str:
    """Single-quote a filtergraph option value.

    Escapes ``\\``, ``'`` and ``:`` inside the quotes. The colon escape is
    required for Windows drive-letter paths (``C:\\fonts\\arial.ttf``): some
    FFmpeg filtergraph parsers treat an unescaped ``:`` as an option
    separator even inside quotes, which breaks ``fontfile``/``textfile``.
    """
    escaped = value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return "'" + escaped + "'"


def _write_text(path: Path, text: str) -> None:
    """Write drawtext input with exactly one character per line break.

    drawtext counts CR and LF as separate breaks, so a CRLF (which Windows
    would write for every newline) shows up as an extra blank line.
    """
    path.write_bytes("\r".join(text.splitlines()).encode("utf-8"))


@dataclass(frozen=True)
class Ink:
    """Where drawn text shows, in pixels from the point it is drawn at."""

    x: int
    y: int
    width: int
    height: int


class Pen:
    """One font at any size, with its texts stored in files for drawtext."""

    _numbers = itertools.count()

    def __init__(self, font: Path | None, tmp_dir: Path) -> None:
        self.font, self.tmp_dir = font, tmp_dir

    def store(self, text: str) -> Path:
        path = self.tmp_dir / f"t{next(self._numbers)}.txt"
        _write_text(path, text)
        return path

    def drawtext(self, text: str, size: int, x: int | str, y: int | str) -> str:
        source = f"textfile={_quote(self.store(text).as_posix())}"
        return f"drawtext={self._options(source, size, x, y)}"

    def _options(self, source: str, size: int, x: int | str, y: int | str) -> str:
        font = f"fontfile={_quote(self.font.as_posix())}:" if self.font else ""
        return (
            f"{font}{source}:expansion=none:fontsize={size}:fontcolor=white"
            f":y_align=font:x={x}:y={y}"
        )

    def measure(self, texts: list[str], size: int) -> dict[str, Ink]:
        """Where each text shows when drawn with ``y_align=font``."""
        return self._measure(texts, size, size)

    def widths(self, inks: dict[str, Ink], size: int) -> dict[str, int]:
        """The ``text_w`` of each measured text: a bit more than its ink."""
        texts = list(inks)
        # Moved to the left by its own width, from a place that is far enough.
        start = (max(map(len, texts)) * 2 + 2) * size
        moved = self._measure(texts, size, f"{start}-text_w")
        return {
            text: start - size - (moved[text].x - ink.x) if ink.width else 0
            for text, ink in inks.items()
        }

    def _measure(self, texts: list[str], size: int, x: int | str) -> dict[str, Ink]:
        texts = list(dict.fromkeys(texts))
        # One filter that gets another text for every frame.
        path = self.tmp_dir / f"measure{next(self._numbers)}.cmd"
        path.write_bytes(commands([
            (index / _RATE, (index + 1) / _RATE, {"drawtext@text": {"text": text}})
            for index, text in enumerate(texts)
        ]).encode("utf-8"))
        # A textfile would win from the texts in the commands.
        drawn = f"drawtext@text={self._options('text=x', size, x, size)}"
        inks = self._inks(
            [f"sendcmd=f={_quote(path.as_posix())}", drawn], len(texts),
            max(map(len, texts)), size,
        )
        return dict(zip(texts, inks))

    def line_height(self, size: int) -> int:
        """Distance between the lines of a text."""
        first, second = self._inks([
            self.drawtext("x", size, size, y) + f":enable='eq(n,{index})'"
            for index, y in enumerate((size, f"{size}+line_h"))
        ], 2, 1, size)
        return second.y - first.y

    def _inks(
        self, filters: list[str], count: int, letters: int, size: int
    ) -> list[Ink]:
        """Draw on *count* black frames and find what shows on each of them."""
        report = _run_ffmpeg_or_raise([
            "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", f"color=black:s={(letters * 2 + 4) * size}x{4 * size}:r={_RATE}",
            "-vf", ",".join([
                "format=gbrp", *filters, "bbox", "metadata=print:file=-",
            ]),
            "-frames:v", str(count), "-f", "null", "-",
        ])
        boxes: dict[int, dict[str, int]] = {}
        frame = 0
        for match in _BBOX_RE.finditer(report):
            if match[1] is not None:
                frame = int(match[1])
            else:
                boxes.setdefault(frame, {})[match[2]] = int(match[3])
        # Text without anything visible has no box.
        return [
            Ink(box["x1"] - size, box["y1"] - size, box["w"], box["h"])
            if (box := boxes.get(index)) else Ink(0, 0, 0, 0)
            for index in range(count)
        ]


def breaks_show(font: Path | None, tmp_dir: Path) -> bool:
    """True when this FFmpeg draws a box at line breaks. Tried once."""
    exe = config.get_toolchain().ffmpeg
    if exe not in _broken:
        inks = Pen(font, tmp_dir).measure(["x", "x\nx"], 40)
        _broken[exe] = inks["x\nx"].width > 1.3 * inks["x"].width
    return _broken[exe]


@dataclass(frozen=True)
class Block:
    """A text, measured so that its lines can be drawn separately."""

    lines: list[str]
    widths: list[int]
    widest: str
    width: int
    height: int
    top: int  # from where the first line is drawn to where it shows
    line_height: int

    def x(self, expression: str, across: float) -> str:
        """Left edge of each line, given that of the block.

        *across* is how the lines are aligned: 0 left, 0.5 centred, 1 right.
        """
        start = expression.replace("text_w", str(self.width))
        return f"{start}+{across}*({self.width}-text_w)" if across else start

    def line_x(self, expression: str, across: float, index: int) -> str:
        """Left edge of line *index*, by the measured widths."""
        start = expression.replace("text_w", str(self.width))
        return f"{start}+{round(across * (self.width - self.widths[index]))}"

    def y(self, expression: str, index: int) -> str:
        """Top of line *index* for ``y_align=font``, given that of the block."""
        start = expression.replace("text_h", str(self.height))
        return f"{start}+{index * self.line_height - self.top}"


def blocks(
    pen: Pen, texts: list[str], size: int, *, single: bool = False
) -> dict[str, Block]:
    """Measure every text in *texts* that has several lines, or with *single* all."""
    split = {text: text.split("\n") for text in texts if single or "\n" in text}
    if not split:
        return {}
    drawn = [line for lines in split.values() for line in lines if line]
    inks = pen.measure(drawn, size)
    widths = {"": 0, **pen.widths(inks, size)}
    inks[""] = Ink(0, 0, 0, 0)
    line_height = pen.line_height(size)
    found = {}
    for text, lines in split.items():
        widest = max(lines, key=widths.__getitem__)
        top, last = inks[lines[0]].y, inks[lines[-1]]
        found[text] = Block(
            lines=lines, widths=[widths[line] for line in lines], widest=widest, width=widths[widest],
            height=(len(lines) - 1) * line_height + last.y + last.height - top,
            top=top, line_height=line_height,
        )
    return found
