"""Caption tools: burned-in subtitles via FFmpeg drawtext.

``add_captions`` renders one ``drawtext`` filter per caption, timed with
``enable='between(t,start,end)'``. Each caption carries its own font, size,
color, outline, optional background box, and vertical alignment, so a single
render can mix styles freely. Caption text is passed to drawtext through
temporary ``textfile`` files, which keeps arbitrary characters (quotes,
colons, commas, unicode, newlines) out of the filtergraph escaping rules.

The optional ``effects`` key is reserved for a future per-caption effect
release; passing it today is a clear ToolError so the namespace stays honest.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import project
from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_duration,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
)

# Caption object fields accepted today. ``effects`` is intentionally absent:
# it is reserved for a future per-caption effect release and rejected with a
# dedicated message when present.
_CAPTION_KEYS = {
    "text",
    "start",
    "end",
    "font",
    "size",
    "color",
    "outline_width",
    "outline_color",
    "box_color",
    "align",
}

_FONT_SUFFIXES = (".ttf", ".otf", ".ttc")

# Friendly name -> file under the Windows Fonts directory. Keys are matched
# after lowercasing and collapsing whitespace; anything not listed is looked
# up as "<name><suffix>" (spaces removed) so "segoe ui bold" still resolves
# when the file exists under that exact spelling.
_FONT_ALIASES = {
    "arial": "arial.ttf",
    "arial bold": "arialbd.ttf",
    "arial italic": "ariali.ttf",
    "arial black": "arialb.ttf",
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
    "verdana bold": "verdeb.ttf",
}

# drawtext color values: #RGB / #RRGGBB / #RRGGBBAA, 0xRRGGBB(AA), or a
# plain named color (white, black, yellow, ...).
_COLOR_RE = re.compile(
    r"^(#[0-9a-fA-F]{3,8}|0x[0-9a-fA-F]{6,8}|[A-Za-z][A-Za-z]{1,23})$"
)

_ALIGNMENTS = ("top", "center", "bottom")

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


def _resolve_font(raw: Any, label: str) -> Path:
    """Resolve a font name or path to an existing font file.

    Absolute paths are used as-is; relative paths resolve against the project
    root. Names are matched against :data:`_FONT_ALIASES` and then probed in
    the Windows Fonts directory (``<name>.ttf/.otf/.ttc``, spaces removed).
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(f"{label} must be a non-empty font name or file path")
    name = raw.strip()
    candidate = Path(name)
    if candidate.is_absolute() or candidate.suffix.lower() in _FONT_SUFFIXES:
        path = candidate if candidate.is_absolute() else project.PROJECT_ROOT / candidate
        if path.is_file():
            return path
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
            return path
    raise ToolError(
        f"{label}: font '{name}' not found. Pass a font file path (e.g. "
        "fonts/myfont.ttf) or an installed font name (e.g. arial, georgia "
        "bold, impact)."
    )


def _check_color(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not _COLOR_RE.match(raw.strip()):
        raise ToolError(
            f"{label} must be a color: #RGB/#RRGGBB/#RRGGBBAA, 0xRRGGBB(AA), "
            f"or a named color like white; got {raw!r}"
        )
    return raw.strip()


def _check_positive_int(raw: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"{label} must be a number, got {raw!r}")
    if not float(raw).is_integer():
        raise ToolError(f"{label} must be a whole number, got {raw!r}")
    value = int(raw)
    if not lo <= value <= hi:
        raise ToolError(f"{label} must be between {lo} and {hi}, got {value}")
    return value


def _check_time(raw: Any, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"{label} must be a number of seconds, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ToolError(f"{label} must be a finite number, got {raw!r}")
    return value


def _parse_captions(raw: Any, duration: float) -> list[dict[str, Any]]:
    """Validate the ``captions`` list and normalize every caption.

    *start*/*end* are seconds; *end* is clamped to the probed input duration
    (a caption starting past the end is an error). Returns one normalized
    dict per caption with resolved font path and defaults applied.
    """
    if not isinstance(raw, list) or not raw:
        raise ToolError("captions must be a non-empty list of caption objects")
    parsed: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        label = f"captions[{index}]"
        if not isinstance(item, dict):
            raise ToolError(f"{label} must be an object, got {type(item).__name__}")
        if "effects" in item:
            raise ToolError(
                f"{label}.effects is reserved for a future per-caption effect "
                "release and is not supported yet; remove the field"
            )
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

        start = _check_time(item.get("start"), f"{label}.start")
        end = _check_time(item.get("end"), f"{label}.end")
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

        font = _resolve_font(item.get("font", "arial"), f"{label}.font")
        size = _check_positive_int(item.get("size", 64), f"{label}.size", 1, 1000)
        color = _check_color(item.get("color", "white"), f"{label}.color")
        outline_width = _check_positive_int(
            item.get("outline_width", 3), f"{label}.outline_width", 0, 20
        )
        outline_color = _check_color(
            item.get("outline_color", "black"), f"{label}.outline_color"
        )
        box_color = None
        if item.get("box_color") is not None:
            box_color = _check_color(item.get("box_color"), f"{label}.box_color")
        align = item.get("align", "bottom")
        if align not in _ALIGNMENTS:
            raise ToolError(
                f"{label}.align must be one of {', '.join(_ALIGNMENTS)}, "
                f"got {align!r}"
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
                "align": align,
            }
        )
    return parsed


def _quote(value: str) -> str:
    """Single-quote a filtergraph option value.

    Escapes ``\\``, ``'`` and ``:`` inside the quotes. The colon escape is
    required for Windows drive-letter paths (``C:\\fonts\\arial.ttf``): some
    FFmpeg filtergraph parsers treat an unescaped ``:`` as an option
    separator even inside quotes, which breaks ``fontfile``/``textfile``.
    """
    escaped = value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return "'" + escaped + "'"


def _y_expression(align: str) -> str:
    if align == "top":
        return "h*0.06"
    if align == "center":
        return "(h-text_h)/2"
    return "h-text_h-h*0.06"


def _drawtext_filter(caption: dict[str, Any]) -> str:
    parts = [
        f"fontfile={_quote(caption['font'].as_posix())}",
        f"textfile={_quote(caption['text_path'].as_posix())}",
        "expansion=none",
        f"fontsize={caption['size']}",
        f"fontcolor={_quote(caption['color'])}",
        f"borderw={caption['outline_width']}",
        f"bordercolor={_quote(caption['outline_color'])}",
        "x=(w-text_w)/2",
        f"y={_y_expression(caption['align'])}",
        f"enable='between(t,{caption['start']},{caption['end']})'",
    ]
    if caption["box_color"] is not None:
        parts += [
            "box=1",
            f"boxcolor={_quote(caption['box_color'])}",
            "boxborderw=12",
        ]
    return "drawtext=" + ":".join(parts)


def register(server: MCPServer) -> None:
    """Register the caption tools on *server*."""

    @server.tool(
        name="add_captions",
        title="Add captions",
        description=(
            "Burn captions/subtitles into an input video with FFmpeg drawtext "
            "and render into output/. 'captions' is a list of caption objects, "
            "each with required 'text' (non-empty string), 'start' and 'end' "
            "(seconds; end is clamped to the input duration, start must be "
            "before it). Optional per-caption fields: 'font' (installed font "
            "name like arial/georgia bold/impact, or a font file path), "
            "'size' (font height in px, 1-1000, default 64), 'color' (font "
            "color: #RRGGBB(AA), 0xRRGGBB(AA), or a named color; default "
            "white), 'outline_width' (0-20, default 3), 'outline_color' "
            "(default black), 'box_color' (optional background box behind the "
            "text), 'align' (top/center/bottom, default bottom). Text is "
            "horizontally centered. The 'effects' key is reserved for a future "
            "release and is rejected today. The video is re-encoded "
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
        captions: Any,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        duration = _probe_duration(resolved)
        if duration is None:
            raise ToolError(
                f"could not determine the duration of {resolved.name}; "
                "caption timing needs a probed duration"
            )
        parsed = _parse_captions(captions, duration)
        clamped = any(
            caption["end"] < float(raw["end"])
            for caption, raw in zip(parsed, captions)
        )

        out_path = _resolve_output(output_name, default=_default_name(resolved))

        # drawtext reads caption text from temp files so quotes, colons,
        # commas, unicode and newlines never touch filtergraph escaping.
        tmp_dir = _make_tmp_dir()
        try:
            for index, caption in enumerate(parsed):
                text_path = tmp_dir / f"caption_{index}.txt"
                text_path.write_text(caption["text"], encoding="utf-8")
                caption["text_path"] = text_path
            filtergraph = ",".join(_drawtext_filter(c) for c in parsed)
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
        result["caption_count"] = len(parsed)
        if clamped:
            result["end_clamped_to_duration"] = True
        return result
