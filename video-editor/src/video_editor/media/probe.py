"""ffprobe wrapper: run ffprobe and build a typed media summary (M4).

Shared by the inspection tools (``get_media_info``) and the output tools
(``get_output_info``) so both report the same structure. The low-level
subprocess handling lives in :mod:`video_editor.media.ffmpeg` (D-001); this
module only adds JSON parsing and summary shaping.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import timing
from . import ffmpeg as runner

# Machine-readable probe report: format + streams only (D-012).
PROBE_ARGS = ["-v", "error", "-print_format", "json", "-show_format", "-show_streams"]


class ProbeFormatError(Exception):
    """ffprobe ran but its output could not be parsed as JSON."""


def probe_media(path: Path) -> dict[str, Any]:
    """Probe *path* and return a summary dict.

    Keys: ``format`` (container, duration, size, bit rate), ``video`` and
    ``audio`` (lists of per-stream summaries, ordered, possibly empty), and
    ``other_streams`` (count of non A/V streams). Raises
    :class:`runner.FFmpegError` when ffprobe cannot run or fails, and
    :class:`ProbeFormatError` when the report is not valid JSON.
    """
    raw = runner.run_ffprobe([str(path), *PROBE_ARGS])
    try:
        report = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProbeFormatError(
            f"ffprobe returned unparsable JSON for {path.name!r}: {exc}"
        ) from exc
    streams = report.get("streams") or []
    info: dict[str, Any] = {
        "format": _format_summary(report.get("format") or {}),
        "video": [],
        "audio": [],
        "other_streams": 0,
    }
    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type == "video":
            info["video"].append(_video_summary(stream))
        elif codec_type == "audio":
            info["audio"].append(_audio_summary(stream))
        else:
            info["other_streams"] += 1
    return info


def _format_summary(fmt: dict) -> dict[str, Any]:
    return {
        "container": fmt.get("format_name"),
        "duration_seconds": _to_float(fmt.get("duration")),
        "size_bytes": _to_int(fmt.get("size")),
        "bit_rate_bps": _to_int(fmt.get("bit_rate")),
    }


def _video_summary(stream: dict) -> dict[str, Any]:
    # Both fps fields describe the same selected rate: r_frame_rate, or
    # avg_frame_rate when the former is unusable ("0/0", "0/1", ...).
    rate = timing.parse_rate(stream.get("r_frame_rate")) or timing.parse_rate(
        stream.get("avg_frame_rate")
    )
    summary = {
        "index": stream.get("index"),
        "codec": stream.get("codec_name"),
        "width": stream.get("width"),
        "height": stream.get("height"),
        "fps": round(float(rate), 3) if rate else None,
        "fps_rational": timing.format_rate(rate) if rate else None,
        "pix_fmt": stream.get("pix_fmt"),
    }
    # How the colours are stored, such as "bt709"; many files do not say.
    color_space = stream.get("color_space")
    if color_space not in (None, "unknown", "reserved"):
        summary["color_space"] = color_space
    # Phones store upright video sideways. FFmpeg turns it when decoding, so
    # report the size as shown, which is what every render works with.
    for side_data in stream.get("side_data_list") or []:
        rotation = _to_int(side_data.get("rotation"))
        if rotation:
            summary["rotation"] = rotation
            if rotation % 180:
                summary["width"], summary["height"] = (
                    summary["height"], summary["width"],
                )
    return summary


def _audio_summary(stream: dict) -> dict[str, Any]:
    return {
        "index": stream.get("index"),
        "codec": stream.get("codec_name"),
        "channels": stream.get("channels"),
        "sample_rate_hz": _to_int(stream.get("sample_rate")),
    }


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None
