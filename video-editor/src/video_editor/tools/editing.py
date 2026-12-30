"""Editing tools (M4): trim_video, concatenate_videos, extract_audio.

These tools render into ``output/`` only and never overwrite an existing file
(DECISIONS.md D-003); inputs resolve through ``project.resolve_chain_input``
(D-005, D-020: inputs may be footage, resources, or earlier renders under
``output/``). Every FFmpeg call goes through ``media.ffmpeg`` (D-001) and
anticipated failures surface as ``ToolError`` with actionable messages
(D-004).

Render strategy (see DECISIONS.md D-013):

* ``extract_audio`` drops the video stream (``-vn``) and keeps only the first
  audio stream, stream-copying it when its codec already matches the
  container implied by the output filename and re-encoding otherwise;
* ``trim_video`` always re-encodes (libx264 + aac) so the cut is frame
  accurate at the requested ``start``/``end``;
* ``concatenate_videos`` joins through ``common.run_concat`` — the same
  helper the M5.1 timeline build uses (D-013): stream copy via the concat
  demuxer when every input is compatible (same video codec/resolution/
  fps/pix_fmt and the same audio signature), otherwise a normalizing
  ``filter_complex`` re-encode (scale/pad to the first input's geometry, fps
  and audio normalization, silent audio for inputs without audio).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_duration,
    _probe_summary,
    _rel,
    _render_result,
    _resolve_input,
    _resolve_output,
    _run_ffmpeg_or_raise,
    run_concat,
)


def register(server: MCPServer) -> None:
    """Register the editing tools on *server* (called from create_server)."""

    @server.tool(
        name="trim_video",
        title="Trim video",
        description=(
            "Cut a segment out of an input media file and render it into "
            "output/. The segment [start, end) is re-encoded frame accurately "
            "(libx264 CRF 18 + AAC 192k); 'end' must be greater than 'start' "
            "and not beyond the input's duration. Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a bare "
            "filename inside output/ (default: <input stem>_trimmed.mp4) and "
            "is never overwritten."
        ),
    )
    def trim_video(
        input: str, start: float, end: float, output_name: str | None = None
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        if not (math.isfinite(start) and math.isfinite(end)):
            raise ToolError("start and end must be finite numbers")
        if start < 0:
            raise ToolError(f"start must be >= 0, got {start}")
        if end <= start:
            raise ToolError(f"end must be greater than start, got end={end}")

        duration = _probe_duration(resolved)
        if duration is None:
            raise ToolError(
                f"could not determine the duration of {input!r}; "
                "trimming needs a probeable media file"
            )
        if end > duration:
            raise ToolError(
                f"end={end} is beyond the input duration {duration:.3f}s"
            )

        out_path = _resolve_output(output_name, default=_default_trim_name(resolved))
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-ss", f"{start:.6f}", "-i", str(resolved),
            "-t", f"{end - start:.6f}",
            "-map", "0:v:0", "-map", "0:a:0?",
            *_VIDEO_ARGS, *_AUDIO_ARGS, *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
        return _render_result(
            resolved, out_path, start=start, end=end, tool="trim_video"
        )

    @server.tool(
        name="concatenate_videos",
        title="Concatenate videos",
        description=(
            "Join two or more input media files into one video rendered into "
            "output/. When all inputs are compatible (same video codec, "
            "resolution, frame rate, pixel format, and the same audio codec/"
            "channels/sample rate) the join is a stream copy; otherwise the "
            "inputs are re-encoded. <geometry> selects the re-encode "
            "canvas (stream-copy joins ignore it): 'first' (default) "
            "normalizes to the first input's geometry, scaling up or "
            "down; 'max' uses the largest width/height across inputs, "
            "scaling up or down; 'fit' uses the largest width/height but "
            "never upscales — smaller inputs stay at native size, "
            "centered on a black canvas. Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ (earlier renders chain in). Output is a "
            "bare filename inside output/ (default: <first stem>_concat.mp4) "
            "and is never overwritten."
        ),
    )
    def concatenate_videos(
        inputs: list[str],
        output_name: str | None = None,
        geometry: str = "first",
    ) -> dict[str, Any]:
        if len(inputs) < 2:
            raise ToolError(
                f"concatenate_videos needs at least 2 inputs, got {len(inputs)}"
            )
        resolved_inputs = [_resolve_input(item) for item in inputs]
        summaries = [_probe_summary(path) for path in resolved_inputs]
        for path, summary in zip(resolved_inputs, summaries):
            if len(summary["video"]) != 1:
                raise ToolError(
                    f"{_rel(path)} must have exactly one video stream, "
                    f"found {len(summary['video'])}"
                )

        out_path = _resolve_output(
            output_name, default=_default_concat_name(resolved_inputs[0])
        )
        method = run_concat(resolved_inputs, summaries, out_path, geometry=geometry)
        result = _render_result(
            resolved_inputs[0], out_path,
            sources=resolved_inputs, tool="concatenate_videos",
        )
        result["method"] = method
        result["geometry"] = geometry
        result["inputs"] = [_rel(path) for path in resolved_inputs]
        result["count"] = len(resolved_inputs)
        return result


    @server.tool(
        name="extract_audio",
        title="Extract audio",
        description=(
            "Pull the first audio stream out of an input video (or audio "
            "file) into output/, dropping the video stream. The output "
            "format follows the filename extension: .mp3 (default), .m4a, "
            ".mp4, .aac, .wav, .flac, .opus, or .ogg. The stream is "
            "stream-copied when its codec already matches the requested "
            "container, and re-encoded otherwise (MP3 q2, AAC 192k, "
            "PCM s16le, FLAC, or Opus 192k). Inputs must live under "
            "input/footage/ or input/resources/<category>/, or output/ "
            "(earlier renders chain in). Output is a bare filename inside "
            "output/ (default: <input stem>_audio.mp3) and is never "
            "overwritten."
        ),
    )
    def extract_audio(
        input: str,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        resolved = _resolve_input(input)
        summary = _probe_summary(resolved)
        if not summary["audio"]:
            raise ToolError(
                f"{_rel(resolved)} has no audio stream to extract"
            )
        ext = (
            Path(output_name).suffix.lower() if output_name else ".mp3"
        )
        spec = _AUDIO_EXTENSIONS.get(ext)
        if spec is None:
            raise ToolError(
                f"unsupported audio extension {ext!r}; supported: "
                f"{', '.join(sorted(_AUDIO_EXTENSIONS))}"
            )

        out_path = _resolve_output(
            output_name, default=_default_extract_name(resolved, ext)
        )
        source_codec = summary["audio"][0].get("codec")
        method = "copy" if source_codec == spec["codec"] else "re-encode"
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-i", str(resolved),
            "-vn", "-map", "0:a:0",
        ]
        if method == "copy":
            argv += ["-c:a", "copy"]
        else:
            argv += list(spec["encoders"])
        if ext in (".m4a", ".mp4"):
            argv += _FASTSTART
        argv.append(str(out_path))
        _run_ffmpeg_or_raise(argv)
        result = _render_result(resolved, out_path, tool="extract_audio")
        result["method"] = method
        result["audio_codec"] = spec["codec"]
        return result


# Output extension -> (ffmpeg encoder args, source codec that can be copied).
_AUDIO_EXTENSIONS: dict[str, dict[str, Any]] = {
    ".mp3": {
        "encoders": ["-c:a", "libmp3lame", "-q:a", "2"], "codec": "mp3",
    },
    ".m4a": {
        "encoders": ["-c:a", "aac", "-b:a", "192k"], "codec": "aac",
    },
    ".mp4": {
        "encoders": ["-c:a", "aac", "-b:a", "192k"], "codec": "aac",
    },
    ".aac": {
        "encoders": ["-c:a", "aac", "-b:a", "192k"], "codec": "aac",
    },
    ".wav": {
        "encoders": ["-c:a", "pcm_s16le"], "codec": "pcm_s16le",
    },
    ".flac": {
        "encoders": ["-c:a", "flac"], "codec": "flac",
    },
    ".opus": {
        "encoders": ["-c:a", "libopus", "-b:a", "192k"], "codec": "opus",
    },
    ".ogg": {
        "encoders": ["-c:a", "libopus", "-b:a", "192k"], "codec": "opus",
    },
}


# ---------------------------------------------------------------------------
# default output names (tool-specific)
# ---------------------------------------------------------------------------


def _default_trim_name(resolved: Path) -> str:
    return f"{resolved.stem}_trimmed.mp4"


def _default_concat_name(first: Path) -> str:
    return f"{first.stem}_concat.mp4"


def _default_extract_name(resolved: Path, ext: str) -> str:
    return f"{resolved.stem}_audio{ext}"