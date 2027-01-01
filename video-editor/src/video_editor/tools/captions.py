"""Caption tools: burned-in subtitles via FFmpeg drawtext.

``add_captions`` renders one ``drawtext`` filter per caption, timed with
``enable='between(t,start,end)'``. Each caption carries its own font, size,
color, outline, optional background box, horizontal/vertical alignment with
offsets and safe margins, optional shadow, and bold/italic style flags, so a
single render can mix styles freely. Captions may also fade in/out, slide
in/out, rotate, wrap at a maximum line width, and be styled via presets.
Caption text is passed to drawtext
through temporary ``textfile`` files, which keeps arbitrary characters
(quotes, colons, commas, unicode, newlines) out of the filtergraph escaping
rules.

The optional ``effects`` key is reserved for a future per-caption effect
release; passing it today is a clear ToolError so the namespace stays honest.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import project
from . import subtitles
from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_summary,
    _rel,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)
from .drawn_text import Block, Pen, _quote, _write_text, blocks, breaks_show

# Caption object fields accepted today. ``effects`` is intentionally absent:
# it is reserved for a future per-caption effect release and rejected with a
# dedicated message when present.
_CAPTION_KEYS = {
    "text",
    "start",
    "end",
    "duration",
    "preset",
    "font",
    "size",
    "color",
    "opacity",
    "text_transform",
    "max_chars_per_line",
    "outline_width",
    "outline_color",
    "box_color",
    "box_padding",
    "box_opacity",
    "align",
    "halign",
    "offset_x",
    "offset_y",
    "margin_x",
    "margin_y",
    "bold",
    "italic",
    "shadow",
    "shadow_color",
    "shadow_x",
    "shadow_y",
    "shadow_blur",
    "fade_in",
    "fade_out",
    "slide_in",
    "slide_out",
    "slide_distance",
    "rotation",
}

_FONT_SUFFIXES = (".ttf", ".otf", ".ttc")

# Sibling-file suffixes probed (in order) when a bold/italic variant of a
# resolved font file is requested. Windows fonts spell these inconsistently
# (arialbd / georgiaz / calibribi / segoeuiz ...), so the probe order matters
# less than covering the common spellings; a missing variant falls back to
# the base font instead of failing the render.
_BOLD_SUFFIXES = ("bd", "b", "bold")
_ITALIC_SUFFIXES = ("i", "ital", "italic")
_BOLD_ITALIC_SUFFIXES = ("bi", "z", "bolditalic", "italbold")

# Friendly name -> file under the Windows Fonts directory. Keys are matched
# after lowercasing and collapsing whitespace; anything not listed is looked
# up as "<name><suffix>" (spaces removed) so "segoe ui bold" still resolves
# when the file exists under that exact spelling.
_FONT_ALIASES = {
    "arial": "arial.ttf",
    "arial bold": "arialbd.ttf",
    "arial italic": "ariali.ttf",
    "arial black": "ariblk.ttf",
    "calibri": "calibri.ttf",
    "calibri bold": "calibrib.ttf",
    "cambria": "cambria.ttc",
    "comic sans ms": "comic.ttf",
    "consolas": "consola.ttf",
    "courier new": "cour.ttf",
    "georgia": "georgia.ttf",
    "georgia bold": "georgiab.ttf",
    "impact": "impact.ttf",
    "segoe ui": "segoeui.ttf",
    "segoe ui bold": "segoeuib.ttf",
    "tahoma": "tahoma.ttf",
    "times new roman": "times.ttf",
    "times new roman bold": "timesbd.ttf",
    "verdana": "verdana.ttf",
    "verdana bold": "verdanab.ttf",
}

# Color values: #RGB(A) / #RRGGBB(AA), 0xRRGGBB(AA), or a
# plain named color (white, black, yellow, ...).
_COLOR_RE = re.compile(
    r"^(#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})"
    r"|0x(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|[A-Za-z]{2,24})$"
)

_ALIGNMENTS = ("top", "center", "bottom")
_HALIGNMENTS = ("left", "center", "right")
_TEXT_TRANSFORMS = ("none", "upper", "lower", "title")

# Named base styles merged *under* the caption's explicit fields. Only
# _CAPTION_KEYS entries may appear here; preset values go through the same
# validation as hand-written ones.
_CAPTION_PRESETS: dict[str, dict[str, Any]] = {
    "subtitle": {"color": "white", "outline_width": 3, "outline_color": "black"},
    "lower_third": {
        "halign": "left",
        "align": "bottom",
        "bold": True,
        "size": 48,
        "color": "white",
        "outline_width": 0,
        "box_color": "#000000CC",
        "box_padding": 16,
        "margin_x": 24,
        "margin_y": 24,
        "shadow": True,
    },
    "karaoke": {
        "bold": True,
        "size": 72,
        "color": "yellow",
        "outline_width": 4,
        "outline_color": "black",
        "align": "center",
    },
    "news": {
        "halign": "left",
        "align": "top",
        "bold": True,
        "size": 44,
        "color": "white",
        "outline_width": 0,
        "box_color": "#003366DD",
        "box_padding": 12,
        "margin_x": 24,
        "margin_y": 24,
    },
    "minimal": {
        "outline_width": 0,
        "color": "white",
        "shadow": True,
        "shadow_blur": 4,
    },
}

_MAX_TEXT_CHARS = 500

# Fallback scratch root (inside the project) used when the system temp
# directory is not writable — e.g. confined/sandboxed environments.
_TMP_FALLBACK_DIRNAME = ".tmp"


def _default_name(resolved: Path) -> str:
    return f"{resolved.stem}_captions.mp4"


def _make_tmp_dir() -> Path:
    """Create a scratch directory for caption text files.

    Uses ``mkdir`` with default permissions instead of ``tempfile.mkdtemp``:
    confined environments may allow directory creation but reject writes
    inside 0700-mode directories. Prefers the system temp directory and falls
    back to ``<project>/.tmp`` when the system temp is not writable. Raises
    ToolError only when neither location works.
    """
    candidates: tuple[Path | None, ...] = (
        None,
        project.PROJECT_ROOT / _TMP_FALLBACK_DIRNAME,
    )
    last_error: OSError | None = None
    for candidate in candidates:
        root = Path(tempfile.gettempdir()) if candidate is None else candidate
        tmp_dir: Path | None = None
        try:
            if candidate is not None:
                root.mkdir(parents=True, exist_ok=True)
            tmp_dir = root / f"ve_captions_{uuid.uuid4().hex[:12]}"
            tmp_dir.mkdir()
            # A directory can be creatable on a read-only/ACL-restricted
            # location; verify that files can actually be written into it.
            probe = tmp_dir / ".probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return tmp_dir
        except OSError as exc:
            last_error = exc
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            continue
    raise ToolError(
        f"cannot create a writable temp directory for caption files: {last_error}"
    )


def _windows_fonts_dir() -> Path:
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    return Path(root) / "Fonts"


def _fontconfig_font(name: str, bold: bool, italic: bool) -> Path | None:
    """Look *name* up with fontconfig, which knows the fonts on Linux.

    ``fc-match`` always answers with something, so another family is accepted
    only for the common Windows names in :data:`_FONT_ALIASES`: captions that
    ask for Arial (the default) then use the closest installed font, such as
    Liberation Sans, while a misspelled name is still reported.
    """
    fc_match = shutil.which("fc-match")
    if os.name == "nt" or fc_match is None:
        return None
    family, name_bold, name_italic = _split_font_style(name)
    pattern = re.sub(r"([\\\-:,=])", r"\\\1", family) + ":scalable=true"
    if bold or name_bold:
        pattern += ":bold"
    if italic or name_italic:
        pattern += ":italic"
    try:
        proc = subprocess.run(
            [fc_match, "-f", "%{file}\n%{family}", pattern],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
            errors="replace", timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    file, _, families = proc.stdout.partition("\n")
    if proc.returncode != 0 or not Path(file).is_file():
        return None
    wanted = " ".join(family.lower().split())
    if wanted in families.lower().split(",") or wanted in _FONT_ALIASES:
        return Path(file)
    return None


def _resolve_font(
    raw: Any, label: str, bold: bool = False, italic: bool = False
) -> Path:
    """Resolve a font name or path to an existing font file.

    Absolute paths are used as-is; relative paths resolve against the project
    root. Names are matched against :data:`_FONT_ALIASES` and then probed in
    the Windows Fonts directory (``<name>.ttf/.otf/.ttc``, spaces removed),
    then looked up with fontconfig on other systems. *bold* and *italic* pick
    the matching variant when there is one.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(f"{label} must be a non-empty font name or file path")
    name = raw.strip()
    candidate = Path(name)
    if candidate.is_absolute() or candidate.suffix.lower() in _FONT_SUFFIXES:
        path = candidate if candidate.is_absolute() else project.PROJECT_ROOT / candidate
        if path.is_file():
            return _resolve_font_variant(path, bold, italic)
        raise ToolError(f"{label}: font file not found: {name}")

    key = re.sub(r"\s+", " ", name.lower())
    fonts_dir = _windows_fonts_dir()
    tried: list[Path] = []
    alias = _FONT_ALIASES.get(key)
    if alias:
        tried.append(fonts_dir / alias)
    for base in (key.replace(" ", ""), key):
        for suffix in _FONT_SUFFIXES:
            tried.append(fonts_dir / f"{base}{suffix}")
    for path in tried:
        if path.is_file():
            return _resolve_font_variant(path, bold, italic)
    found = _fontconfig_font(name, bold, italic)
    if found is not None:
        return found
    raise ToolError(
        f"{label}: font '{name}' not found. Pass a font file path (e.g. "
        "fonts/myfont.ttf) or an installed font name (e.g. arial, georgia "
        "bold, impact)."
    )


def _split_font_style(name: str) -> tuple[str, bool, bool]:
    """Split style words out of a font *name*, e.g. ``'georgia bold'``.

    Returns ``(base_name, bold, italic)``. Only the exact words ``bold`` and
    ``italic`` count, so names like ``arial black`` are left untouched.
    """
    tokens = name.split()
    lowered = [token.lower() for token in tokens]
    bold = "bold" in lowered
    italic = "italic" in lowered
    if not (bold or italic):
        return name.strip(), False, False
    kept = [token for token, low in zip(tokens, lowered) if low not in ("bold", "italic")]
    return (" ".join(kept) if kept else name.strip()), bold, italic


def _resolve_font_variant(base: Path, bold: bool, italic: bool) -> Path:
    """Return a bold/italic sibling of *base* when one exists, else *base*.

    ``drawtext`` has no bold/italic flags, so styles are resolved by probing
    sibling font files next to the base font (``arial.ttf`` -> ``arialbd.ttf``
    -> ``arialbi.ttf``). When no variant file exists (e.g. ``impact``), the
    base font is used as-is rather than failing the render.
    """
    if not (bold or italic):
        return base
    if bold and italic:
        suffixes = _BOLD_ITALIC_SUFFIXES
    elif bold:
        suffixes = _BOLD_SUFFIXES
    else:
        suffixes = _ITALIC_SUFFIXES
    for suffix in suffixes:
        for ext in _FONT_SUFFIXES:
            candidate = base.with_name(base.stem + suffix + ext)
            if candidate.is_file():
                return candidate
    return base


def _check_color(raw: Any, label: str) -> str:
    """Validate a color and return it in a form FFmpeg reads."""
    if not isinstance(raw, str) or not _COLOR_RE.match(raw.strip()):
        raise ToolError(
            f"{label} must be a color: #RGB/#RRGGBB/#RRGGBBAA, 0xRRGGBB(AA), "
            f"or a named color like white; got {raw!r}"
        )
    color = raw.strip()
    if color.startswith("#") and len(color) <= 5:
        # FFmpeg does not know the short form, where #FA0 means #FFAA00.
        color = "#" + "".join(digit * 2 for digit in color[1:])
    return color


def _apply_alpha(color: str, opacity: float, *, strict: bool = False, label: str = "color") -> str:
    """Return *color* as a hex color carrying *opacity* (0-1) as its alpha.

    Hex (``#``) and ``0x`` colors gain or replace an ``AA`` channel. Named
    colors cannot carry alpha: with ``strict=True`` that is a ToolError
    (used for ``box_opacity``), otherwise the name is returned unchanged
    (used for the shadow halo, where the offset alone softens the shadow).
    Opacity 1.0 leaves the color exactly as given.
    """
    if opacity >= 1.0:
        return color
    alpha = int(round(opacity * 255))
    if color.startswith("#"):
        digits = color[1:]
        if len(digits) in (3, 4):
            digits = "".join(ch * 2 for ch in digits)
        if len(digits) == 6:
            return f"#{digits}{alpha:02X}"
        if len(digits) == 8:
            return f"#{digits[:6]}{alpha:02X}"
        return color
    if color.startswith("0x"):
        digits = color[2:]
        if len(digits) == 6:
            return f"#{digits}{alpha:02X}"
        if len(digits) == 8:
            return f"#{digits[:6]}{alpha:02X}"
        return color
    if strict:
        raise ToolError(
            f"{label} must be a hex (#RRGGBB) or 0x color to set an alpha "
            f"channel; got named color {color!r}"
        )
    return color


def _check_int(raw: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"{label} must be a number, got {raw!r}")
    if not float(raw).is_integer():
        raise ToolError(f"{label} must be a whole number, got {raw!r}")
    value = int(raw)
    if not lo <= value <= hi:
        raise ToolError(f"{label} must be between {lo} and {hi}, got {value}")
    return value


def _check_positive_int(raw: Any, label: str, lo: int, hi: int) -> int:
    return _check_int(raw, label, lo, hi)


def _check_bool(raw: Any, label: str) -> bool:
    if not isinstance(raw, bool):
        raise ToolError(f"{label} must be a boolean (true/false), got {raw!r}")
    return raw


def _check_opacity(raw: Any, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"{label} must be a number between 0 and 1, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ToolError(f"{label} must be between 0 and 1, got {value}")
    return value


def _check_time(raw: Any, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"{label} must be a number of seconds, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ToolError(f"{label} must be a finite number, got {raw!r}")
    return value


def _wrap_text(text: str, max_chars: int) -> str:
    """Word-wrap *text* to at most *max_chars* characters per line.

    Words longer than the limit are hard-split. Whitespace runs collapse to
    single spaces; line breaks in the result separate drawtext lines.
    """
    lines: list[str] = []
    current = ""
    for word in text.split():
        if len(word) > max_chars:
            if current:
                lines.append(current)
                current = ""
            for offset in range(0, len(word), max_chars):
                lines.append(word[offset : offset + max_chars])
            continue
        candidate = f"{current} {word}" if current else word
        if len(candidate) <= max_chars:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return "\n".join(lines)


def _transform_text(text: str, mode: str) -> str:
    return text if mode == "none" else getattr(text, mode)()


def _parse_captions(
    raw: Any, duration: float, name: str = "captions"
) -> list[dict[str, Any]]:
    """Validate the ``captions`` list and normalize every caption.

    *start*/*end* (or *start*/*duration*) are seconds; *end* is clamped to
    the probed input duration (a caption starting past the end is an error).
    Returns one normalized dict per caption with resolved font path and
    defaults applied.
    """
    if not isinstance(raw, list) or not raw:
        raise ToolError("captions must be a non-empty list of caption objects")
    parsed: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        label = f"{name}[{index}]"
        if not isinstance(item, dict):
            raise ToolError(f"{label} must be an object, got {type(item).__name__}")
        if "effects" in item:
            raise ToolError(
                f"{label}.effects is reserved for a future per-caption effect "
                "release and is not supported yet; remove the field"
            )
        if "preset" in item:
            preset = item["preset"]
            if not isinstance(preset, str) or preset not in _CAPTION_PRESETS:
                raise ToolError(
                    f"{label}.preset must be one of "
                    f"{', '.join(sorted(_CAPTION_PRESETS))}, got {preset!r}"
                )
            # Preset values are base styling; explicit fields win.
            item = {
                **_CAPTION_PRESETS[preset],
                **{key: value for key, value in item.items() if key != "preset"},
            }
        unknown = set(item) - _CAPTION_KEYS
        if unknown:
            raise ToolError(
                f"{label} has unknown field(s): {', '.join(sorted(unknown))}. "
                f"Supported: {', '.join(sorted(_CAPTION_KEYS))}."
            )

        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ToolError(f"{label}.text must be a non-empty string")
        text = text.strip()
        if len(text) > _MAX_TEXT_CHARS:
            raise ToolError(
                f"{label}.text is too long ({len(text)} chars, max "
                f"{_MAX_TEXT_CHARS})"
            )
        text_transform = item.get("text_transform", "none")
        if text_transform not in _TEXT_TRANSFORMS:
            raise ToolError(
                f"{label}.text_transform must be one of "
                f"{', '.join(_TEXT_TRANSFORMS)}, got {text_transform!r}"
            )
        text = _transform_text(text, text_transform)
        if item.get("max_chars_per_line") is not None:
            max_chars = _check_int(
                item.get("max_chars_per_line"),
                f"{label}.max_chars_per_line",
                4,
                500,
            )
            text = _wrap_text(text, max_chars)

        start = _check_time(item.get("start"), f"{label}.start")
        if "end" in item and "duration" in item:
            raise ToolError(
                f"{label} specify either 'end' or 'duration', not both"
            )
        if "end" in item:
            end = _check_time(item.get("end"), f"{label}.end")
        elif "duration" in item:
            caption_duration = _check_time(
                item.get("duration"), f"{label}.duration"
            )
            if caption_duration <= 0:
                raise ToolError(
                    f"{label}.duration must be > 0, got {caption_duration}"
                )
            end = start + caption_duration
        else:
            raise ToolError(f"{label} needs either 'end' or 'duration'")
        if start < 0:
            raise ToolError(f"{label}.start must be >= 0, got {start}")
        if start >= duration:
            raise ToolError(
                f"{label}.start ({start}) is beyond the input duration "
                f"({duration:.2f}s)"
            )
        if end <= start:
            raise ToolError(f"{label}.end ({end}) must be greater than start ({start})")
        end = min(end, duration)

        bold = _check_bool(item.get("bold", False), f"{label}.bold")
        italic = _check_bool(item.get("italic", False), f"{label}.italic")
        raw_font = item.get("font", "arial")
        if isinstance(raw_font, str) and (
            Path(raw_font.strip()).is_absolute()
            or Path(raw_font.strip()).suffix.lower() in _FONT_SUFFIXES
        ):
            # Explicit file: style words in the path are meaningless, so
            # bold/italic come only from the flags (sibling probing).
            font = _resolve_font(raw_font, f"{label}.font", bold, italic)
        else:
            # Friendly name: style words already in the name (e.g.
            # "georgia bold") count, combined with the explicit flags.
            base_name, name_bold, name_italic = (
                _split_font_style(raw_font)
                if isinstance(raw_font, str)
                else (raw_font, False, False)
            )
            font = _resolve_font(
                base_name,
                f"{label}.font",
                bold or name_bold,
                italic or name_italic,
            )
        size = _check_positive_int(item.get("size", 64), f"{label}.size", 1, 1000)
        color = _check_color(item.get("color", "white"), f"{label}.color")
        opacity = _check_opacity(item.get("opacity", 1.0), f"{label}.opacity")
        if opacity < 1.0:
            # Bake the alpha into the color; named colors cannot carry one.
            color = _apply_alpha(color, opacity, strict=True, label=f"{label}.color")
        outline_width = _check_positive_int(
            item.get("outline_width", 3), f"{label}.outline_width", 0, 20
        )
        outline_color = _check_color(
            item.get("outline_color", "black"), f"{label}.outline_color"
        )
        box_color = None
        if item.get("box_color") is not None:
            box_color = _check_color(item.get("box_color"), f"{label}.box_color")
        box_opacity = None
        if item.get("box_opacity") is not None:
            box_opacity = _check_opacity(
                item.get("box_opacity"), f"{label}.box_opacity"
            )
        box_padding = _check_int(
            item.get("box_padding", 12), f"{label}.box_padding", 0, 100
        )
        if box_opacity is not None:
            # An opacity without a color is a semi-transparent scrim
            # (black by default); with a hex/0x color it rewrites that
            # color's alpha channel.
            if box_color is None:
                box_color = _apply_alpha("#000000", box_opacity)
            else:
                box_color = _apply_alpha(
                    box_color, box_opacity, strict=True, label=f"{label}.box_color"
                )
        align = item.get("align", "bottom")
        if align not in _ALIGNMENTS:
            raise ToolError(
                f"{label}.align must be one of {', '.join(_ALIGNMENTS)}, "
                f"got {align!r}"
            )
        halign = item.get("halign", "center")
        if halign not in _HALIGNMENTS:
            raise ToolError(
                f"{label}.halign must be one of {', '.join(_HALIGNMENTS)}, "
                f"got {halign!r}"
            )
        offset_x = _check_int(item.get("offset_x", 0), f"{label}.offset_x", -1000, 1000)
        offset_y = _check_int(item.get("offset_y", 0), f"{label}.offset_y", -1000, 1000)
        margin_x = _check_int(item.get("margin_x", 0), f"{label}.margin_x", 0, 1000)
        margin_y = _check_int(item.get("margin_y", 0), f"{label}.margin_y", 0, 1000)
        shadow = _check_bool(item.get("shadow", False), f"{label}.shadow")
        shadow_color = _check_color(
            item.get("shadow_color", "black"), f"{label}.shadow_color"
        )
        shadow_x = _check_int(item.get("shadow_x", 2), f"{label}.shadow_x", -50, 50)
        shadow_y = _check_int(item.get("shadow_y", 2), f"{label}.shadow_y", -50, 50)
        shadow_blur = _check_int(
            item.get("shadow_blur", 0), f"{label}.shadow_blur", 0, 20
        )
        span = end - start

        def _check_effect_time(raw_value: Any, field: str) -> float:
            value = _check_time(raw_value, f"{label}.{field}")
            if value < 0:
                raise ToolError(f"{label}.{field} must be >= 0, got {value}")
            if value > span:
                raise ToolError(
                    f"{label}.{field} ({value:g}) exceeds the caption "
                    f"duration ({span:g}s)"
                )
            return value

        fade_in = _check_effect_time(item.get("fade_in", 0.0), "fade_in")
        fade_out = _check_effect_time(item.get("fade_out", 0.0), "fade_out")
        slide_in = _check_effect_time(item.get("slide_in", 0.0), "slide_in")
        slide_out = _check_effect_time(item.get("slide_out", 0.0), "slide_out")
        slide_distance = _check_int(
            item.get("slide_distance", 60), f"{label}.slide_distance", 1, 500
        )
        rotation_raw = item.get("rotation", 0.0)
        if (
            isinstance(rotation_raw, bool)
            or not isinstance(rotation_raw, (int, float))
            or not math.isfinite(float(rotation_raw))
        ):
            raise ToolError(
                f"{label}.rotation must be a finite number of degrees, "
                f"got {rotation_raw!r}"
            )
        rotation = float(rotation_raw)
        if not -180 <= rotation <= 180:
            raise ToolError(
                f"{label}.rotation must be between -180 and 180 degrees, "
                f"got {rotation}"
            )
        if rotation != 0:
            # The installed FFmpeg build's drawtext has no ``rotation``
            # option, so a non-zero angle can only ever fail at render
            # time. Reject it up front with an actionable message.
            raise ToolError(
                f"{label}.rotation is not supported by this FFmpeg "
                f"build's drawtext (got {rotation} degrees); use 0"
            )

        parsed.append(
            {
                "text": text,
                "start": start,
                "end": end,
                "font": font,
                "size": size,
                "color": color,
                "outline_width": outline_width,
                "outline_color": outline_color,
                "box_color": box_color,
                "box_padding": box_padding,
                "align": align,
                "halign": halign,
                "offset_x": offset_x,
                "offset_y": offset_y,
                "margin_x": margin_x,
                "margin_y": margin_y,
                "bold": bold,
                "italic": italic,
                "shadow": shadow,
                "shadow_color": shadow_color,
                "shadow_x": shadow_x,
                "shadow_y": shadow_y,
                "shadow_blur": shadow_blur,
                "fade_in": fade_in,
                "fade_out": fade_out,
                "slide_in": slide_in,
                "slide_out": slide_out,
                "slide_distance": slide_distance,
                "rotation": rotation,
            }
        )
    return parsed


def _shifted(base: str, delta: int) -> str:
    """Apply a pixel *delta* to an FFmpeg expression base, omitting zero."""
    if delta == 0:
        return base
    return f"{base}+{delta}" if delta > 0 else f"{base}{delta}"


def _x_expression(halign: str, margin_x: int = 0, offset_x: int = 0) -> str:
    # Edge-anchored alignments keep a 6% safe inset plus the configured
    # margin; offsets then shift the result along the axis. Centered text
    # ignores the margin (it is already centred) and only takes the offset.
    if halign == "left":
        return _shifted("w*0.06", margin_x + offset_x)
    if halign == "right":
        return _shifted("w-text_w-w*0.06", offset_x - margin_x)
    return _shifted("(w-text_w)/2", offset_x)


def _y_expression(align: str, margin_y: int = 0, offset_y: int = 0) -> str:
    # Top/bottom keep the historical 6% inset plus the configured margin
    # (inward); centered text ignores the margin and only takes the offset.
    if align == "top":
        return _shifted("h*0.06", margin_y + offset_y)
    if align == "center":
        return _shifted("(h-text_h)/2", offset_y)
    return _shifted("h-text_h-h*0.06", offset_y - margin_y)


def _fmt_number(value: float) -> str:
    """Compact number formatting for filtergraph expressions (``0.3``, not ``0.30000000004``)."""
    return f"{value:g}"


def _alpha_expression(caption: dict[str, Any]) -> str | None:
    """drawtext ``alpha`` expression for ``fade_in``/``fade_out``, or None.

    Ramps 0->1 over ``fade_in`` seconds after ``start`` and 1->0 over
    ``fade_out`` seconds before ``end`` (both evaluated per frame from ``t``);
    when both are set the dimmer of the two ramps wins.
    """
    fade_in = caption.get("fade_in", 0.0)
    fade_out = caption.get("fade_out", 0.0)
    if not fade_in and not fade_out:
        return None
    start = caption["start"]
    end = caption["end"]
    up = down = None
    if fade_in:
        up = (
            f"if(lt(t,{_fmt_number(start + fade_in)}),"
            f"max(0,(t-{_fmt_number(start)})/{_fmt_number(fade_in)}),1)"
        )
    if fade_out:
        down = (
            f"if(gt(t,{_fmt_number(end - fade_out)}),"
            f"max(0,({_fmt_number(end)}-t)/{_fmt_number(fade_out)}),1)"
        )
    if up and down:
        return f"min({up},{down})"
    return up or down


def _slide_terms(caption: dict[str, Any]) -> str:
    """Additive ``x`` expression terms for slide-in / slide-out, or "".

    Slide-in starts ``slide_distance`` px to the left of the resting position
    and eases into place over ``slide_in`` seconds; slide-out drifts the same
    distance to the right over ``slide_out`` seconds before ``end``.
    """
    slide_in = caption.get("slide_in", 0.0)
    slide_out = caption.get("slide_out", 0.0)
    if not slide_in and not slide_out:
        return ""
    distance = caption.get("slide_distance", 60)
    terms = ""
    if slide_in:
        terms += (
            f"-{distance}+{distance}*max(0,min(1,"
            f"(t-{_fmt_number(caption['start'])})/{_fmt_number(slide_in)}))"
        )
    if slide_out:
        terms += (
            f"+{distance}*max(0,min(1,"
            f"(t-{_fmt_number(caption['end'] - slide_out)})/"
            f"{_fmt_number(slide_out)}))"
        )
    return terms


def _caption_x(caption: dict[str, Any]) -> str:
    return _x_expression(
        caption.get("halign", "center"),
        caption.get("margin_x", 0),
        caption.get("offset_x", 0),
    ) + _slide_terms(caption)


def _drawtext_filter(caption: dict[str, Any], *, halo: bool = False) -> str:
    """Build one drawtext filter for *caption*."""
    return "drawtext=" + ":".join(_drawtext_parts(caption, halo=halo))


def _drawtext_parts(caption: dict[str, Any], *, halo: bool = False) -> list[str]:
    """The options of the drawtext filter for *caption*.

    With ``halo=True`` the filter draws only the softened shadow layer used
    to approximate ``shadow_blur`` (drawtext shadows are hard-edged, so the
    halo is a wider, fainter copy of the shadow drawn underneath the main
    pass). The main pass carries the shadow itself, the outline, and the
    optional background box; shadow and box are independent and combine.
    Both passes share the same position and fade so the shadow tracks the
    text exactly.
    """
    x_expression = _caption_x(caption)
    y_expression = _y_expression(
        caption.get("align", "bottom"),
        caption.get("margin_y", 0),
        caption.get("offset_y", 0),
    )
    alpha = _alpha_expression(caption)
    if halo:
        # Expand the shadow offset away from the anchor in the shadow's
        # direction and fade the color, so the halo reads as a soft edge.
        shadow_x = caption.get("shadow_x", 2)
        shadow_y = caption.get("shadow_y", 2)
        blur = caption.get("shadow_blur", 0)
        halo_x = shadow_x + (blur if shadow_x >= 0 else -blur)
        halo_y = shadow_y + (blur if shadow_y >= 0 else -blur)
        parts = [
            f"fontfile={_quote(caption['font'].as_posix())}",
            f"textfile={_quote(caption['text_path'].as_posix())}",
            "expansion=none",
            f"fontsize={caption['size']}",
            f"fontcolor={_quote(_apply_alpha(caption.get('shadow_color', 'black'), 0.25))}",
            "borderw=0",
            f"bordercolor={_quote(caption.get('shadow_color', 'black'))}",
            f"x='{x_expression}'",
            f"y='{y_expression}'",
            f"enable='between(t,{caption['start']},{caption['end']})'",
            f"shadowcolor={_quote(caption.get('shadow_color', 'black'))}",
            f"shadowx={halo_x}",
            f"shadowy={halo_y}",
        ]
        if alpha:
            parts.append(f"alpha='{alpha}'")
        return parts

    parts = [
        f"fontfile={_quote(caption['font'].as_posix())}",
        f"textfile={_quote(caption['text_path'].as_posix())}",
        "expansion=none",
        f"fontsize={caption['size']}",
        f"fontcolor={_quote(caption['color'])}",
        f"borderw={caption['outline_width']}",
        f"bordercolor={_quote(caption['outline_color'])}",
        f"x='{x_expression}'",
        f"y='{y_expression}'",
        f"enable='between(t,{caption['start']},{caption['end']})'",
    ]
    if alpha:
        parts.append(f"alpha='{alpha}'")
    if caption.get("shadow", False):
        parts += [
            f"shadowcolor={_quote(caption.get('shadow_color', 'black'))}",
            f"shadowx={caption.get('shadow_x', 2)}",
            f"shadowy={caption.get('shadow_y', 2)}",
        ]
    if caption["box_color"] is not None:
        parts += [
            "box=1",
            f"boxcolor={_quote(caption['box_color'])}",
            f"boxborderw={caption.get('box_padding', 12)}",
        ]
    return parts


def _halign_share(caption: dict[str, Any]) -> float:
    return {"left": 0.0, "center": 0.5, "right": 1.0}[caption.get("halign", "center")]


def _with(parts: list[str], **options: str) -> list[str]:
    """*parts* with these options added, or replaced."""
    kept = [part for part in parts if part.split("=", 1)[0] not in options]
    return kept + [f"{name}={value}" for name, value in options.items()]


def _caption_y(caption: dict[str, Any]) -> str:
    return _y_expression(
        caption.get("align", "bottom"),
        caption.get("margin_y", 0),
        caption.get("offset_y", 0),
    )


def _box_only(caption: dict[str, Any]) -> dict[str, Any]:
    """*caption* with nothing visible but the box behind the text."""
    return {**caption, "color": "black@0", "outline_width": 0, "shadow": False}


def _separate_lines(caption: dict[str, Any], pen: Pen, block: Block) -> list[str]:
    """The filters for *caption* with one drawtext for each line."""
    x, y = _caption_x(caption), _caption_y(caption)

    def lines(halo: bool) -> list[list[str]]:
        # The lines of a caption start at the same point.
        return [
            _with(
                _drawtext_parts(
                    {**caption, "box_color": None, "text_path": pen.store(line)},
                    halo=halo,
                ),
                y_align="font", x=f"'{block.x(x, 0)}'", y=f"'{block.y(y, index)}'",
            )
            for index, line in enumerate(block.lines) if line
        ]

    filters = []
    if caption.get("shadow", False) and caption.get("shadow_blur", 0) > 0:
        filters += lines(halo=True)
    if caption["box_color"] is not None:
        filters.append(_with(
            _drawtext_parts({**_box_only(caption), "text_path": pen.store(block.widest)}),
            y_align="font", boxh=str(block.height),
            x=f"'{block.x(x, 0)}'", y=f"'{y.replace('text_h', str(block.height))}'",
        ))
    filters += lines(halo=False)
    return ["drawtext=" + ":".join(parts) for parts in filters]


def _drawtext_filters(caption: dict[str, Any]) -> list[str]:
    """Return the drawtext filters for *caption* (halo first, then main)."""
    text = caption["text"]
    if "\n" in text:
        tmp_dir = caption["text_path"].parent
        if breaks_show(caption["font"], tmp_dir):
            pen = Pen(caption["font"], tmp_dir)
            return _separate_lines(
                caption, pen, blocks(pen, [text], caption["size"])[text]
            )
    filters: list[str] = []
    if caption.get("shadow", False) and caption.get("shadow_blur", 0) > 0:
        filters.append(_drawtext_filter(caption, halo=True))
    filters.append(_drawtext_filter(caption))
    return filters


# Fields that come from the subtitle file itself.
_CUE_KEYS = {"text", "start", "end", "duration"}


def _parse_subtitles(
    path: Path, style: Any, duration: float, video: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, int]:
    """Captions for a subtitle file, plus how many cues were used and skipped.

    All captions share one style. Without explicit values the text size
    follows the size of the picture, and only lines that would not fit are
    wrapped.
    """
    if style is None:
        style = {}
    if not isinstance(style, dict):
        raise ToolError(f"subtitle_style must be an object, got {type(style).__name__}")
    fixed = _CUE_KEYS & set(style)
    if fixed:
        raise ToolError(
            f"subtitle_style cannot set {', '.join(sorted(fixed))}; the "
            "subtitle file provides them"
        )
    style = dict(style)
    highlight = style.pop("highlight_color", None)
    if highlight is not None:
        highlight = _check_color(highlight, "subtitle_style.highlight_color")
    width, height = video["width"], video["height"]
    preset = _CAPTION_PRESETS.get(str(style.get("preset")), {})
    if style.get("size") is None and "size" not in preset:
        style = {**style, "size": max(round(min(width, height) / 18), 8)}
    base = _parse_captions(
        [{**style, "text": "x", "start": 0, "end": duration}],
        duration, "subtitle_style",
    )[0]
    base["highlight_color"] = highlight
    base["text_align"] = {"left": "L", "center": "C", "right": "R"}[base["halign"]]

    cues = subtitles.read_srt(path)
    usable = [
        cue._replace(end=min(cue.end, duration)) for cue in cues
        if cue.text and cue.start < min(cue.end, duration)
    ]
    if not usable:
        raise ToolError(
            f"{path.name} has no subtitle that falls inside the video "
            f"({duration:.2f}s)"
        )

    if highlight is not None and not any(cue.words for cue in usable):
        raise ToolError(
            f"highlight_color needs the time of each word, which {path.name} does "
            "not have; make the file with create_subtitles and word_times=true"
        )

    limit = style.get("max_chars_per_line")
    # An average letter is about half as wide as the text is high.
    fitting = max(int(width * 0.88 / (base["size"] * 0.55)), 4)
    captions = []
    for cue in subtitles.without_overlaps(usable):
        if not cue.text:
            continue
        mode = style.get("text_transform", "none")
        text = _transform_text(cue.text, mode)
        if limit is not None:
            text = _wrap_text(text, int(limit))
        else:
            text = "\n".join(
                _wrap_text(line, fitting) if len(line) > fitting else line
                for line in text.split("\n")
            )
        caption = {**base, "text": text, "start": cue.start, "end": cue.end}
        if highlight is not None:
            if len(text) != len(cue.text):
                cue = _transformed_words(cue, mode)
            caption["spoken"] = subtitles.spoken(cue, text)
        for field in ("fade_in", "fade_out", "slide_in", "slide_out"):
            # Short subtitles get a shorter effect instead of an error.
            caption[field] = min(base[field], (cue.end - cue.start) / 2)
        captions.append(caption)
    return captions, len(usable), len(cues) - len(usable)


def _transformed_words(cue: subtitles.Cue, mode: str) -> subtitles.Cue:
    """*cue* with its word times moved along with letters that became longer.

    In capitals, for example, the German sharp s turns into two letters.
    """
    solid = "".join(cue.text.split())
    return cue._replace(words=tuple(
        (len(_transform_text(solid[:position], mode)), time)
        for position, time in cue.words
    ))


def _subtitle_filters(captions: list[dict[str, Any]], tmp_dir: Path) -> list[str]:
    """One drawtext (two with a blurred shadow) that shows all *captions*.

    With an FFmpeg that draws boxes at line breaks, one for every line. The
    same goes for highlighted words, which need to know where the lines are.
    """
    if captions[0]["highlight_color"] is not None or (
        any("\n" in c["text"] for c in captions)
        and breaks_show(captions[0]["font"], tmp_dir)
    ):
        return _subtitle_line_filters(captions, tmp_dir)
    layers = [("drawtext@subtitles", False)]
    if captions[0]["shadow"] and captions[0]["shadow_blur"] > 0:
        layers.insert(0, ("drawtext@subtitles_halo", True))

    entries = []
    for caption in captions:
        options = {"text": caption["text"]}
        slide = _slide_terms(caption)
        if slide:
            options["x"] = _caption_x(caption)
        alpha = _alpha_expression(caption)
        if alpha:
            options["alpha"] = alpha
        entries.append((
            caption["start"], caption["end"], {name: options for name, _ in layers}
        ))
    command_path = tmp_dir / "subtitles.cmd"
    command_path.write_bytes(subtitles.commands(entries).encode("utf-8"))

    filters = [f"sendcmd=f={_quote(command_path.as_posix())}"]
    for name, halo in layers:
        # Same options as a single caption, except those the commands set.
        full = _drawtext_parts({**captions[0], "text_path": command_path}, halo=halo)
        parts = [
            part for part in full if not part.startswith(("textfile=", "enable="))
        ]
        parts += ["text=x", "enable=0", f"text_align={captions[0]['text_align']}"]
        filters.append(f"{name}=" + ":".join(parts))
    return filters


def _subtitle_line_filters(
    captions: list[dict[str, Any]], tmp_dir: Path
) -> list[str]:
    """Like :func:`_subtitle_filters`, with a drawtext for each line."""
    first = captions[0]
    pen = Pen(first["font"], tmp_dir)
    highlight = first["highlight_color"] is not None
    measured = blocks(
        pen, [c["text"] for c in captions], first["size"], single=highlight
    )
    count = max(len(block.lines) for block in measured.values())
    # name -> (caption it draws, whether it is the soft shadow)
    layers: dict[str, tuple[dict[str, Any], bool]] = {}
    plain = {**first, "box_color": None}
    boxed = first["box_color"] is not None
    if first["shadow"] and first["shadow_blur"] > 0:
        for index in range(count):
            layers[f"drawtext@subtitles_halo{index}"] = (plain, True)
    if boxed:
        layers["drawtext@subtitles_box"] = (_box_only(first), False)
    for index in range(count):
        layers[f"drawtext@subtitles{index}"] = (plain, False)

    entries = []
    for caption in captions:
        x, y = _caption_x(caption), _caption_y(caption)
        common = {}
        alpha = _alpha_expression(caption)
        if alpha:
            common["alpha"] = alpha
        block = measured.get(caption["text"])
        shown = {}
        if block is None:
            line = {**common, "text": caption["text"], "x": x, "y": y, "y_align": "text"}
            box = {**line, "boxh": "0"}
            lines = [line]
        else:
            across = _halign_share(caption)
            lines = [
                {**common, "text": text, "y": block.y(y, index), "y_align": "font",
                 "x": block.line_x(x, across, index) if highlight
                 else block.x(x, across)}
                for index, text in enumerate(block.lines)
            ]
            box = {
                **common, "text": block.widest, "x": block.x(x, 0),
                "y": y.replace("text_h", str(block.height)),
                "y_align": "font", "boxh": str(block.height),
            }
        if boxed:
            shown["drawtext@subtitles_box"] = box
        for index, line in enumerate(lines):
            if line["text"]:
                for prefix in ("drawtext@subtitles_halo", "drawtext@subtitles"):
                    if f"{prefix}{index}" in layers:
                        shown[f"{prefix}{index}"] = line
        entries.append((caption["start"], caption["end"], shown))
    command_path = tmp_dir / "subtitles.cmd"
    command_path.write_bytes(subtitles.commands(entries).encode("utf-8"))

    filters = [f"sendcmd=f={_quote(command_path.as_posix())}"]
    for name, (caption, halo) in layers.items():
        full = _drawtext_parts({**caption, "text_path": command_path}, halo=halo)
        parts = [part for part in full if not part.startswith("textfile=")]
        filters.append(f"{name}=" + ":".join(_with(parts, text="x", enable="0")))
    if highlight:
        filters += _highlight_filters(captions, measured, pen)
    return filters


def _highlight_filters(
    captions: list[dict[str, Any]], measured: dict[str, Block], pen: Pen
) -> list[str]:
    """Draw the word that is being said again, in another colour."""
    first = captions[0]
    # The end of a line up to and including a word shows where that word is.
    texts = []
    for caption in captions:
        lines = measured[caption["text"]].lines
        for _, _, parts in caption["spoken"]:
            for number, begin, end in parts:
                texts += [lines[number][:end], lines[number][begin:end]]
    if not texts:
        return []
    inks = pen.measure(texts, first["size"])

    entries = []
    count = 1
    for caption in captions:
        block = measured[caption["text"]]
        x, y = _caption_x(caption), _caption_y(caption)
        alpha = _alpha_expression(caption)
        for start, end, parts in caption["spoken"]:
            shown = {}
            for index, (number, begin, stop) in enumerate(parts):
                word = block.lines[number][begin:stop]
                until, ink = inks[block.lines[number][:stop]], inks[word]
                offset = until.x + until.width - ink.x - ink.width
                shown[f"drawtext@subtitles_word{index}"] = {
                    "text": word, "y": block.y(y, number),
                    "x": f"{block.line_x(x, _halign_share(caption), number)}+{offset}",
                    **({"alpha": alpha} if alpha else {}),
                }
            count = max(count, len(parts))
            entries.append((start, end, shown))
    path = pen.tmp_dir / "words.cmd"
    path.write_bytes(subtitles.commands(entries).encode("utf-8"))
    look = {
        **first, "color": first["highlight_color"], "box_color": None,
        "shadow": False, "text_path": path,
    }
    parts = [p for p in _drawtext_parts(look) if not p.startswith("textfile=")]
    options = ":".join(_with(parts, text="x", enable="0", y_align="font"))
    return [
        f"sendcmd=f={_quote(path.as_posix())}",
        *(f"drawtext@subtitles_word{index}={options}" for index in range(count)),
    ]


def register(server: MCPServer) -> None:
    """Register the caption tools on *server*."""

    @server.tool(
        name="add_captions",
        title="Add captions",
        description=(
            "Burn captions/subtitles into an input video with FFmpeg drawtext "
            "and render into output/. 'captions' is a list of caption objects, "
            "each with required 'text' (non-empty string) and 'start' plus "
            "either 'end' or 'duration' (seconds; end is clamped to the input "
            "duration, start must be before it). Optional per-caption fields: "
            "'preset' (subtitle/lower_third/karaoke/news/minimal; base styling "
            "that explicit fields override), 'font' (installed font "
            "name like arial/georgia bold/impact, or a font file path), "
            "'size' (font height in px, 1-1000, default 64), 'color' (font "
            "color: #RRGGBB(AA), 0xRRGGBB(AA), or a named color; default "
            "white), 'opacity' (text opacity 0-1, default 1; needs a hex/0x "
            "'color'), 'text_transform' (none/upper/lower/title, default "
            "none), 'max_chars_per_line' (word-wrap at this width, 4-500), "
            "'outline_width' (0-20, default 3), 'outline_color' "
            "(default black), 'box_color' (optional background box behind the "
            "text), 'box_padding' (box padding in px, 0-100, default 12; "
            "only with a box), 'box_opacity' (0-1; makes the box "
            "semi-transparent, or adds a black scrim when 'box_color' is "
            "absent; needs a hex/0x 'box_color'), 'align' (top/center/bottom, "
            "default bottom), 'halign' (left/center/right, default center), "
            "'offset_x'/'offset_y' (signed px shift, -1000..1000, default 0), "
            "'margin_x'/'margin_y' (extra safe-margin px, 0-1000, default 0), "
            "'bold'/'italic' (booleans, default false; fall back to "
            "the base font when it has no such variant), 'shadow' (boolean, "
            "default false) with 'shadow_color' (default black), "
            "'shadow_x'/'shadow_y' (-50..50, default 2) and 'shadow_blur' "
            "(0-20, default 0; approximated, drawtext shadows are "
            "hard-edged), 'fade_in'/'fade_out' (seconds, 0 to the caption "
            "duration, default 0), 'slide_in'/'slide_out' (seconds, default "
            "0; horizontal, from the left in and to the right out) with "
            "'slide_distance' (px, 1-500, default 60), and 'rotation' "
            "(degrees, -180..180, default 0; must be 0 — this FFmpeg "
            "build's drawtext has no rotation option). The 'effects' key "
            "is reserved "
            "for a future release and is rejected today. "
            "'subtitle_file' burns in an .srt file instead of, or together "
            "with, 'captions' (at least one is required). Its times and texts "
            "come from the file; 'subtitle_style' is an optional object with "
            "any of the caption fields above except text/start/end/duration, "
            "applied to every subtitle. Its extra field 'highlight_color' "
            "shows each word in that color while it is said (karaoke or "
            "social media style); it needs a file made by create_subtitles "
            "with word_times=true. Without a 'size' the text is sized to "
            "the picture and long lines are wrapped to fit. Subtitles after "
            "the end of the video are skipped. The video is re-encoded "
            "(libx264 CRF 18 + AAC 192k) and any audio stream is preserved. "
            "Inputs must live under input/footage/ or input/resources/"
            "<category>/, or output/ (earlier renders chain in). Output is "
            "a bare filename inside output/ (default: "
            "<input stem>_captions.mp4) and is never overwritten."
        ),
    )
    def add_captions(
        input: str,
        # ``Any`` on purpose: the strict ``list[dict]`` annotation makes the
        # framework's argument validation reject bad shapes with a raw pydantic
        # dump. ``_parse_captions`` below validates the same contract and
        # raises friendly ToolErrors instead (see the tool description).
        captions: Any = None,
        output_name: str | None = None,
        subtitle_file: str | None = None,
        subtitle_style: Any = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        duration = summary["format"].get("duration_seconds")
        if duration is None:
            raise ToolError(
                f"could not determine the duration of {resolved.name}; "
                "caption timing needs a probed duration"
            )
        if subtitle_file is None:
            if subtitle_style is not None:
                raise ToolError("subtitle_style needs a subtitle_file")
            if captions is None:
                raise ToolError("provide captions, a subtitle_file, or both")
        parsed = [] if captions is None else _parse_captions(captions, duration)
        cues: list[dict[str, Any]] = []
        used = skipped = 0
        if subtitle_file is not None:
            if not summary["video"]:
                raise ToolError(f"{resolved.name} has no video stream")
            srt_path = _resolve_input(subtitle_file)
            cues, used, skipped = _parse_subtitles(
                srt_path, subtitle_style, duration, summary["video"][0]
            )

        def _raw_end(raw: dict[str, Any]) -> float:
            # ``end`` may have been expressed as ``start`` + ``duration``.
            if "end" in raw:
                return float(raw["end"])
            return float(raw["start"]) + float(raw["duration"])

        clamped = any(
            caption["end"] < _raw_end(raw) for caption, raw in zip(parsed, captions or ())
        )

        out_path = _resolve_output(output_name, default=_default_name(resolved))

        # drawtext reads caption text from temp files so quotes, colons,
        # commas, unicode and newlines never touch filtergraph escaping.
        tmp_dir = _make_tmp_dir()
        try:
            for index, caption in enumerate(parsed):
                text_path = tmp_dir / f"caption_{index}.txt"
                _write_text(text_path, caption["text"])
                caption["text_path"] = text_path
            filters = _subtitle_filters(cues, tmp_dir) if cues else []
            filters += [f for c in parsed for f in _drawtext_filters(c)]
            filtergraph = ",".join(filters)
            argv = [
                "-hide_banner", "-loglevel", "error", "-n",
                "-i", str(resolved),
                "-vf", filtergraph,
                "-map", "0:v:0", "-map", "0:a:0?",
                *_VIDEO_ARGS, "-pix_fmt", "yuv420p",
                *_AUDIO_ARGS, *_FASTSTART,
                str(out_path),
            ]
            _run_ffmpeg_or_raise(argv)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if tmp_dir.parent.name == _TMP_FALLBACK_DIRNAME:
                # Remove the fallback root itself when it became empty again.
                try:
                    tmp_dir.parent.rmdir()
                except OSError:
                    pass

        result = _render_result(resolved, out_path, tool="add_captions")
        result["caption_count"] = len(parsed) + used
        if subtitle_file is not None:
            result["subtitle_file"] = _rel(srt_path)
            result["subtitles_skipped"] = skipped
        if clamped:
            result["end_clamped_to_duration"] = True
        return result
