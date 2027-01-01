"""Draw the titles of a timeline project for ``render_composite``.

Each title is first drawn once as a transparent picture, which the render then
shows, fades and moves. The text is measured with FFmpeg before it is drawn, so
long text is wrapped, and made smaller where needed, to stay inside the frame.

Every line is drawn by its own ``drawtext`` filter: FFmpeg 8.0 draws an empty
box at a line break inside one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import titles
from ..layout import POSITIONS
from .annotate_video import _label_font
from .captions import _check_color, _quote, _resolve_font, _write_text
from .common import _run_ffmpeg_or_raise
from .composite_graph import _format_fps, _format_seconds

_MARGIN = 0.06  # of the frame, on each side
_FILL = 0.97  # of the free width: words are measured one by one
_MAX_HEIGHT = 0.8  # of the frame
_MIN_SIZE = 8  # pixels
_SUBTITLE = 0.6  # size relative to the text
_LINE = 1.2  # distance between lines, relative to the size
_PAD_X, _PAD_Y = 0.5, 0.35  # space in the box around the text, likewise
_FADE = 0.4  # seconds to appear, and to disappear
_SLIDE = 0.04  # of the frame width
_BATCH = 40  # texts per command, which Windows limits in length
_SAMPLE = "Hg"  # shows how far letters reach up and down

_ALPHA_RE = re.compile(r"(?:#|0x)[0-9a-fA-F]{6}([0-9a-fA-F]{2})")
_BBOX_RE = re.compile(r"^frame:(\d+)|lavfi\.bbox\.(x1|y1|w|h)=(\d+)", re.MULTILINE)


@dataclass(frozen=True)
class TitleImage:
    """A drawn title, and where its top left corner goes in the frame."""

    title_id: str
    path: Path
    x: int
    y: int
    start_frame: int
    end_frame: int
    animation: str


@dataclass(frozen=True)
class _Ink:
    """Where drawn text shows, in pixels from the point it is drawn at."""

    x: int
    y: int
    width: int
    height: int


class _Pen:
    """One font at any size, with its texts stored in files for drawtext."""

    def __init__(self, font: Path | None, tmp_dir: Path) -> None:
        self.font, self.tmp_dir = font, tmp_dir

    def drawtext(self, text: str, size: int, x: int, y: int) -> str:
        path = self.tmp_dir / f"t{len(list(self.tmp_dir.glob('t*.txt')))}.txt"
        _write_text(path, text)
        font = f"fontfile={_quote(self.font.as_posix())}:" if self.font else ""
        return (
            f"drawtext={font}textfile={_quote(path.as_posix())}:expansion=none"
            f":fontsize={size}:fontcolor=white:y_align=font:x={x}:y={y}"
        )

    def measure(self, texts: list[str], size: int) -> dict[str, _Ink]:
        """Draw every text on a frame of its own and see which pixels change."""
        found: dict[str, _Ink] = {}
        texts = list(dict.fromkeys(texts))
        for first in range(0, len(texts), _BATCH):
            batch = texts[first:first + _BATCH]
            width = (max(map(len, batch)) * 2 + 4) * size
            filters = [
                self.drawtext(text, size, size, size) + f":enable='eq(n,{index})'"
                for index, text in enumerate(batch)
            ]
            report = _run_ffmpeg_or_raise([
                "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", f"color=black:s={width}x{4 * size}:r=25",
                "-vf", ",".join(
                    ["format=gbrp", *filters, "bbox", "metadata=print:file=-"]
                ),
                "-frames:v", str(len(batch)), "-f", "null", "-",
            ])
            boxes: dict[int, dict[str, int]] = {}
            frame = 0
            for match in _BBOX_RE.finditer(report):
                if match[1] is not None:
                    frame = int(match[1])
                else:
                    boxes.setdefault(frame, {})[match[2]] = int(match[3])
            for index, text in enumerate(batch):
                box = boxes.get(index)
                if box is None:  # nothing visible
                    found[text] = _Ink(0, 0, 0, 0)
                else:
                    found[text] = _Ink(
                        box["x1"] - size, box["y1"] - size, box["w"], box["h"]
                    )
        return found


def _paragraphs(text: str) -> list[list[str]]:
    return [words for line in text.splitlines() if (words := line.split())]


def _wrap(
    paragraphs: list[list[str]], widths: dict[str, float], space: float, limit: float
) -> list[str]:
    """Lines no wider than *limit*, unless a single word is."""
    lines = []
    for words in paragraphs:
        line, length = [words[0]], widths[words[0]]
        for word in words[1:]:
            if length + space + widths[word] <= limit:
                line.append(word)
                length += space + widths[word]
            else:
                lines.append(" ".join(line))
                line, length = [word], widths[word]
        lines.append(" ".join(line))
    return lines


def _balance(
    paragraphs: list[list[str]], widths: dict[str, float], space: float, limit: float
) -> list[str]:
    """Wrap into as few lines as possible, without a lone word on the last one."""
    balanced = []
    for words in paragraphs:
        lines = _wrap([words], widths, space, limit)
        longest = max(widths[word] for word in words)
        for step in range(1, 40):
            narrower = max(limit * (1 - step / 40), longest)
            attempt = _wrap([words], widths, space, narrower)
            if len(attempt) > len(lines):
                break
            lines = attempt
        balanced += lines
    return balanced


def draw(
    title: dict[str, Any], index: int, width: int, height: int, tmp_dir: Path
) -> TitleImage:
    """Draw *title* for a frame of *width* x *height* into *tmp_dir*."""
    name = f"title {title['id']!r}"
    title = titles.resolve(title)
    color = _check_color(title["color"], f"{name}: color")
    box = None
    if title["background"] != "none":
        box = _check_color(title["background"], f"{name}: background")
    if title["font"] is None:
        bold, regular = _bold_or_plain(), _label_font(None)
    else:
        bold = regular = _resolve_font(title["font"], f"{name}: font")
    tmp_dir = tmp_dir / f"title_{index}"
    tmp_dir.mkdir()
    pens = [_Pen(bold, tmp_dir), _Pen(regular, tmp_dir)]
    blocks = [_paragraphs(title["text"]), _paragraphs(title["subtitle"])]

    # Measure the words once. Their widths grow with the size, so the rest is
    # arithmetic.
    wanted = max(round(title["size"] * min(width, height)), _MIN_SIZE)
    widths, spaces = [], []
    for pen, paragraphs in zip(pens, blocks):
        if not paragraphs:
            widths.append({})
            spaces.append(0.0)
            continue
        ink = pen.measure([*(w for p in paragraphs for w in p), "x x", "xx"], wanted)
        widths.append({text: box_.width / wanted for text, box_ in ink.items()})
        spaces.append((ink["x x"].width - ink["xx"].width) / wanted)

    pad = (_PAD_X, _PAD_Y) if box else (0.0, 0.0)
    room = width * (1 - 2 * _MARGIN)
    size = wanted
    while True:
        sizes = [size, max(round(size * _SUBTITLE), 1)]
        limit = (room - 2 * pad[0] * size) * _FILL
        lines = [
            _balance(paragraphs, {w: v * s for w, v in known.items()}, space * s, limit)
            for paragraphs, known, space, s in zip(blocks, widths, spaces, sizes)
        ]
        longest = max(
            (known[word] * s for paragraphs, known, s in zip(blocks, widths, sizes)
             for words in paragraphs for word in words),
            default=0,
        )
        tall = sum(len(some) * s for some, s in zip(lines, sizes)) * _LINE
        if longest <= limit and tall + 2 * pad[1] * size <= height * _MAX_HEIGHT:
            break
        if size <= _MIN_SIZE:
            raise ToolError(f"{name}: the text is too long for the frame")
        size = max(min(size - 1, int(size * 0.95)), _MIN_SIZE)

    # Place the lines under each other, by the letters that show.
    measured = [
        pen.measure([*some, _SAMPLE], s) if some else {}
        for pen, some, s in zip(pens, lines, sizes)
    ]
    block_width = max(ink[line].width for some, ink in zip(lines, measured) for line in some)
    across, down = POSITIONS[title["position"]]
    pad_x, pad_y = round(pad[0] * size), round(pad[1] * size)
    bleed = round(size / 2)  # room for the shadow
    filters = []
    bottom = top = bleed + pad_y
    for pen, some, ink, s in zip(pens, lines, measured, sizes):
        if not some:
            continue
        sample = ink[_SAMPLE]
        for number, line in enumerate(some):
            y = top + round(number * _LINE * s)
            x = bleed + pad_x + round(across * (block_width - ink[line].width))
            filters.append(pen.drawtext(line, s, x - ink[line].x, y - sample.y))
            bottom = y + sample.height
        top = bottom + round(0.3 * size)
    box_width, box_height = block_width + 2 * pad_x, bottom + pad_y - bleed
    canvas = f"s={box_width + 2 * bleed}x{box_height + 2 * bleed}:d=1:r=1"

    # White text on black is the mask that gives the colour its transparency,
    # in place of the transparency the colour itself may have.
    alpha = _ALPHA_RE.fullmatch(color)
    fainter = f"lutyuv=y=val*{int(alpha[1], 16) / 255:.4f}," if alpha else ""
    graph = [
        f"color=black:{canvas},format=gbrp,{','.join(filters)},"
        f"extractplanes=g,{fainter}{'null[mask]' if box else 'split[mask][under]'}",
        f"color={color}:{canvas},format=gbrp[ink]",
        "[ink][mask]alphamerge[text]",
    ]
    if box:
        graph += [
            f"color=black@0:{canvas},format=gbrap,drawbox=x={bleed}:y={bleed}"
            f":w={box_width}:h={box_height}:color={box}:t=fill:replace=1[base]",
        ]
    else:
        drop = max(round(size / 25), 1)
        graph += [
            f"[under]scroll=vpos={drop / (box_height + 2 * bleed):.6f},"
            f"gblur=sigma={size / 14:.3f},lutyuv=y=val*0.75[shade]",
            f"color=black:{canvas},format=gbrp[dark]",
            "[dark][shade]alphamerge[base]",
        ]
    graph.append("[base][text]overlay=format=gbrp,format=rgba[out0]")
    path = tmp_dir / "title.png"
    _run_ffmpeg_or_raise([
        "-hide_banner", "-loglevel", "error", "-y",
        # As an input: FFmpeg 9.1 on Windows can crash on a -filter_complex
        # without input files.
        "-f", "lavfi", "-i", ";".join(graph),
        "-frames:v", "1", "-update", "1", "-f", "image2", str(path),
    ])
    left = _MARGIN * width + across * (room - box_width)
    upper = _MARGIN * height + down * (height * (1 - 2 * _MARGIN) - box_height)
    return TitleImage(
        title_id=title["id"],
        path=path,
        x=round(left) - bleed,
        y=round(upper) - bleed,
        start_frame=title["start_frame"],
        end_frame=title["start_frame"] + title["duration_frames"],
        animation=title["animation"],
    )


def _bold_or_plain() -> Path | None:
    try:
        return _resolve_font("arial", "font", bold=True)
    except ToolError:
        return None  # no font lookup on this machine


def title_filters(
    images: list[TitleImage], *, first_input: int, fps: float,
    width: int, height: int, source: str, output: str,
) -> list[str]:
    """Filters that show the *images*, inputs from *first_input*, on [source]."""
    # Players read HD video as BT.709; FFmpeg would write BT.601.
    hd = max(width, height) >= 1280 or min(width, height) > 576
    filters = []
    previous = source
    for index, image in enumerate(images):
        length = image.end_frame - image.start_frame
        start = _format_seconds(image.start_frame, fps)
        end = _format_seconds(image.end_frame, fps)
        steps = [
            f"[{first_input + index}:v]setpts=PTS-STARTPTS+{start}/TB",
            f"fps={_format_fps(fps)}",
            f"scale=out_color_matrix={'bt709' if hd else 'bt601'}:out_range=tv",
            "setsar=1", "format=yuva420p",
            f"tpad=stop={length}:stop_mode=clone", f"trim=end_frame={length}",
        ]
        fade = min(_FADE, length / fps / 3)
        x = str(image.x)
        if image.animation != "none":
            steps += [
                f"fade=t=in:st={start}:d={fade:.6f}:alpha=1",
                f"fade=t=out:st={(image.end_frame / fps) - fade:.6f}"
                f":d={fade:.6f}:alpha=1",
            ]
        if image.animation == "slide":
            # Fast at first, then slowing down.
            x = (
                f"'{image.x}-{_SLIDE * width:.1f}"
                f"*pow(1-clip((t-{start})/{fade:.6f},0,1),2)'"
            )
        filters.append(",".join(steps) + f"[title{index}]")
        label = output if index == len(images) - 1 else f"titled{index}"
        filters.append(
            f"[{previous}][title{index}]overlay=x={x}:y={image.y}"
            f":eof_action=pass:shortest=0:enable='between(t,{start},{end})'[{label}]"
        )
        previous = label
    return filters
