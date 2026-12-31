"""Helpers shared across tool modules.

``output_inventory`` backs both ``get_project_status`` (inspection) and the
``list_output_files`` output tool, so the two always agree on shape. The render
helpers below are shared by the editing tools (``trim_video``,
``concatenate_videos``) and the effect tools, so every input/output resolution,
FFmpeg invocation, and result shape stays consistent (D-003, D-004, D-005,
D-013).
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from .. import asset_registry, config, project
from ..media import ffmpeg as runner
from ..media import probe as probe_mod

# Shared re-encode profile for every render (D-013): H.264 + AAC in an MP4
# container with faststart for streaming.
_VIDEO_ARGS = ["-c:v", "libx264", "-preset", "medium", "-crf", "18"]
# Puts silence before sound that starts later than the picture. Needed before
# any filter that resets timestamps or changes the timing of the sound, which
# would otherwise lose or misplace that delay.
_SOUND_FROM_START = "aresample=async=1:first_pts=0"

# FFmpeg 9.1 made "nmr" the default AAC coder, and it can loop forever at 192k
# when sound follows silence. "twoloop" was the default before that.
_AUDIO_ARGS = ["-c:a", "aac", "-b:a", "192k", "-aac_coder", "twoloop"]
_FASTSTART = ["-movflags", "+faststart"]


def output_inventory() -> list[dict[str, Any]]:
    """List files under output/ as {path, size_bytes, modified_at}, sorted by
    path. VCS ``.gitkeep`` placeholders are skipped so the inventory reflects
    real rendered outputs only."""
    if not project.OUTPUT_DIR.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in project.OUTPUT_DIR.rglob("*"):
        if not path.is_file() or path.name == ".gitkeep":
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append(
            {
                "path": path.relative_to(project.PROJECT_ROOT).as_posix(),
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(
                    stat.st_mtime, timezone.utc
                ).isoformat(timespec="seconds"),
            }
        )
    items.sort(key=lambda item: item["path"])
    return items


# ---------------------------------------------------------------------------
# input/output resolution (D-003, D-005, D-018, D-020)
# ---------------------------------------------------------------------------


def _resolve_input(raw: str) -> Path:
    """Resolve a media tool input; previous renders under output/ chain in.

    D-020: media tools accept anything ``project.resolve_chain_input`` allows
    — footage, resources, and earlier renders under ``output/`` — so edits
    can be chained. Path-safety rules (no traversal, no root escape, must
    exist) are unchanged.
    """
    try:
        return project.resolve_chain_input(raw)
    except project.PathSafetyError as exc:
        raise ToolError(str(exc)) from exc


def _resolve_output(output_name: str | None, *, default: str) -> Path:
    name = output_name if output_name is not None and output_name.strip() else default
    try:
        out_path = project.resolve_output_name(name)
    except project.PathSafetyError as exc:
        raise ToolError(str(exc)) from exc
    try:
        project.ensure_output_absent(out_path)
    except project.OutputExistsError as exc:
        raise ToolError(str(exc)) from exc
    return out_path


def _rel(path: Path) -> str:
    return path.relative_to(project.PROJECT_ROOT).as_posix()


# ---------------------------------------------------------------------------
# probing
# ---------------------------------------------------------------------------


def _probe_summary(path: Path) -> dict[str, Any]:
    """Probe *path*, translating runner/probe failures into ToolError."""
    try:
        return probe_mod.probe_media(path)
    except runner.FFmpegError as exc:
        raise ToolError(runner.error_message(exc)) from exc
    except probe_mod.ProbeFormatError as exc:
        raise ToolError(str(exc)) from exc


def _probe_duration(path: Path) -> float | None:
    return _probe_summary(path)["format"].get("duration_seconds")


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def _run_ffmpeg_or_raise(argv: list[str]) -> str:
    """Run one render and return its stdout; renders are re-encodes, so the timeout is generous by
    default and overridable via ``VIDEO_EDITOR_EDIT_TIMEOUT`` (config)."""
    dump_path = os.environ.get("VE_DUMP_ARGV")
    if dump_path:
        Path(dump_path).write_text(json.dumps(argv), encoding="utf-8")
    try:
        return runner.run_ffmpeg(argv, timeout=config.get_edit_timeout())
    except runner.FFmpegError as exc:
        raise ToolError(runner.error_message(exc)) from exc
    except config.ToolchainError as exc:
        # Bad VIDEO_EDITOR_EDIT_TIMEOUT or missing toolchain: keep the
        # D-011 structured-error shape for tools.
        raise ToolError(str(exc)) from exc


def _render_result(
    input_path: Path,
    out_path: Path,
    *,
    start: float | None = None,
    end: float | None = None,
    sources: list[Path] | None = None,
    tool: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "input": _rel(input_path),
        "output": _rel(out_path),
        "output_size_bytes": out_path.stat().st_size,
    }
    if start is not None and end is not None:
        result["start"] = start
        result["end"] = end
        result["requested_duration_seconds"] = end - start
    try:
        summary = probe_mod.probe_media(out_path)
        duration = summary["format"].get("duration_seconds")
        if duration is not None:
            result["output_duration_seconds"] = duration
        # M5.4: also expose the output frame rate and audio sample rate so
        # callers can verify normalization without a separate probe.
        if summary["video"]:
            fps = summary["video"][0].get("fps")
            if fps is not None:
                result["output_fps"] = fps
        if summary["audio"]:
            rate = summary["audio"][0].get("sample_rate_hz")
            if rate is not None:
                result["output_sample_rate_hz"] = rate
    except (runner.FFmpegError, probe_mod.ProbeFormatError):
        pass  # the render succeeded; probe diagnostics must not fail the tool
    # D-020: record lineage for the asset registry. register_render is
    # best-effort and never raises, so a registry problem cannot fail the tool.
    asset_registry.register_render(out_path, sources or [input_path], tool=tool)
    return result


# ---------------------------------------------------------------------------
# concat joining (D-013) — shared by concatenate_videos (M4) and the
# timeline build (M5.1): stream copy via the concat demuxer when every
# input is compatible, otherwise a normalizing filter_complex re-encode.
# ---------------------------------------------------------------------------


def _audio_signature(summary: dict[str, Any]) -> tuple[Any, ...]:
    audio = summary["audio"]
    if not audio:
        return ("none",)
    first = audio[0]
    return (first["codec"], first["channels"], first["sample_rate_hz"])


def concat_compatible(summaries: list[dict[str, Any]]) -> bool:
    """True when every input shares video codec/geometry/fps/pix_fmt and audio signature.

    Precondition: every summary has exactly one video stream (callers check
    this before probing/joining). A single summary is trivially compatible.
    """
    reference = summaries[0]["video"][0]
    ref_audio = _audio_signature(summaries[0])
    for summary in summaries[1:]:
        video = summary["video"][0]
        if (
            video["codec"] != reference["codec"]
            or video["width"] != reference["width"]
            or video["height"] != reference["height"]
            or video.get("rotation") != reference.get("rotation")
            or video["fps"] != reference["fps"]
            or video["pix_fmt"] != reference["pix_fmt"]
        ):
            return False
        if _audio_signature(summary) != ref_audio:
            return False
    return True


def run_concat(
    inputs: list[Path],
    summaries: list[dict[str, Any]],
    out_path: Path,
    trims: list[tuple[float, float | None] | None] | None = None,
    geometry: str = "first",
) -> str:
    """Join *inputs* into *out_path* using the D-013 strategy.

    Every input must already be resolved and probed (exactly one video
    stream each). *trims* holds one entry per input: ``None`` (no trim) or
    ``(start_seconds, end_seconds)`` where ``end_seconds`` may be ``None``
    for "to the end of the file"; a trim is applied frame-accurately and
    forces the re-encode path, because a stream-copy concat can only cut on
    container boundaries. *geometry* selects the re-encode canvas: ``"first"``
    (default) normalizes to the first input's geometry, scaling up or down;
    ``"max"`` uses the largest width/height across inputs, scaling up or
    down; ``"fit"`` uses the largest width/height but never upscales a clip
    — smaller clips stay at native size, centered on a black canvas.
    Stream-copy joins have identical geometry by definition, so *geometry*
    has no effect there. Returns the join method actually used: ``"copy"``
    (stream copy via the concat demuxer) or ``"re-encode"`` (normalizing
    filter_complex). Raises ToolError on an anticipated failure (D-011);
    out_path must not exist yet (the ``-n`` flag enforces D-003).
    """
    if trims is None:
        trims = [None] * len(inputs)
    if len(trims) != len(inputs):
        raise ToolError(
            f"trims must have one entry per input ({len(inputs)}), "
            f"got {len(trims)}"
        )
    if any(trim is not None for trim in trims):
        _concat_reencode(inputs, summaries, out_path, trims, geometry=geometry)
        return "re-encode"
    if concat_compatible(summaries):
        _concat_copy(inputs, out_path)
        return "copy"
    _concat_reencode(inputs, summaries, out_path, geometry=geometry)
    return "re-encode"


def _concat_copy(inputs: list[Path], out_path: Path) -> None:
    """Stream-copy join via the concat demuxer (all inputs compatible)."""
    list_fd, list_name = tempfile.mkstemp(
        prefix="video-editor-concat-", suffix=".txt"
    )
    try:
        with open(list_fd, "w", encoding="utf-8", newline="\n") as handle:
            for path in inputs:
                # Forward slashes keep the demuxer parser unambiguous on
                # Windows; single quotes are escaped per ffmpeg rules.
                quoted = str(path).replace("\\", "/").replace("'", "'\\''")
                handle.write(f"file '{quoted}'\n")
        argv = [
            "-hide_banner", "-loglevel", "error", "-n",
            "-f", "concat", "-safe", "0", "-i", list_name,
            "-c", "copy", *_FASTSTART,
            str(out_path),
        ]
        _run_ffmpeg_or_raise(argv)
    finally:
        Path(list_name).unlink(missing_ok=True)


def _concat_reencode(
    inputs: list[Path],
    summaries: list[dict[str, Any]],
    out_path: Path,
    trims: list[tuple[float, float | None] | None] | None = None,
    geometry: str = "first",
) -> None:
    """Normalizing re-encode join via filter_complex (inputs differ or trims)."""
    if geometry not in ("first", "max", "fit"):
        raise ToolError(
            f"geometry must be 'first', 'max' or 'fit', got {geometry!r}"
        )
    if trims is None:
        trims = [None] * len(inputs)
    reference = summaries[0]["video"][0]
    fps = reference["fps"]
    if geometry == "first":
        width = reference["width"]
        height = reference["height"]
        if not width or not height:
            raise ToolError(
                "could not determine the resolution of the first input; "
                "joining inputs needs probeable video geometry to normalize"
            )
    else:
        # "max" / "fit": canvas is the largest width/height across inputs.
        # A clip without probeable geometry cannot be placed on that canvas.
        dimensions = [
            (summary["video"][0]["width"], summary["video"][0]["height"])
            for summary in summaries
        ]
        if any(not w or not h for w, h in dimensions):
            raise ToolError(
                f"geometry={geometry!r} needs probeable video geometry for "
                "every input"
            )
        width = max(w for w, _ in dimensions)
        height = max(h for _, h in dimensions)

    filters: list[str] = []
    any_audio = any(summary["audio"] for summary in summaries)

    for index, summary in enumerate(summaries):
        trim = trims[index]
        if trim is not None:
            start_s, end_s = trim
            # Microseconds: FFmpeg's own option resolution. ":g" keeps only
            # six significant digits, which is off by whole frames in long files.
            trim_spec = f"start={start_s:.6f}"
            if end_s is not None:
                trim_spec += f":end={end_s:.6f}"
            v_trim = f"trim={trim_spec},setpts=PTS-STARTPTS,"
            a_trim = (
                f"{_SOUND_FROM_START},atrim={trim_spec},asetpts=PTS-STARTPTS,"
            )
        else:
            v_trim = ""
            a_trim = ""
        if geometry == "fit":
            # Never upscale: cap each dimension at the canvas size, then pad.
            # The commas live inside single quotes so the filtergraph parser
            # passes them through to the expression evaluator.
            scale = (
                f"scale=w='min({width},iw)':h='min({height},ih)':"
                f"force_original_aspect_ratio=decrease"
            )
        else:
            scale = (
                f"scale={width}:{height}:"
                f"force_original_aspect_ratio=decrease"
            )
        chain = (
            f"[{index}:v]{v_trim}{scale},"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )
        if fps:
            chain += f",fps={fps:g}"
        chain += f",format=yuv420p[v{index}]"
        filters.append(chain)
        if any_audio:
            if summary["audio"]:
                filters.append(
                    f"[{index}:a]{a_trim}aresample=44100,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{index}]"
                )
            else:
                # anullsrc is an infinite source and stalls the concat filter;
                # synthesize finite silence matching the segment's video
                # length exactly (the trimmed length when the clip carries a
                # trim). The concat filter does not trim surplus audio from
                # its output, so any overshoot would lengthen the joined file.
                if trim is not None:
                    start_s, end_s = trim
                    duration = (
                        (end_s - start_s)
                        if end_s is not None
                        else (
                            summary["format"].get("duration_seconds") or 0
                        )
                        - start_s
                    )
                else:
                    duration = summary["format"].get("duration_seconds")
                if not duration or duration <= 0:
                    raise ToolError(
                        f"{_rel(inputs[index])} has no audio stream and no "
                        "determinable duration, so silent audio for the "
                        "concat could not be synthesized"
                    )
                filters.append(
                    f"aevalsrc=0|0:d={duration:.3f}:s=44100:c=stereo,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{index}]"
                )

    # concat expects its inputs interleaved per segment ([v0][a0][v1][a1]...),
    # and input pads must precede the filter name; labels placed after it are
    # parsed as outputs ("6 > 2" link error otherwise).
    if any_audio:
        input_pads = "".join(f"[v{i}][a{i}]" for i in range(len(inputs)))
        filters.append(
            f"{input_pads}concat=n={len(inputs)}:v=1:a=1[vout][aout]"
        )
    else:
        input_pads = "".join(f"[v{i}]" for i in range(len(inputs)))
        filters.append(
            f"{input_pads}concat=n={len(inputs)}:v=1:a=0[vout]"
        )

    argv = [
        "-hide_banner", "-loglevel", "error", "-n",
    ]
    for path in inputs:
        argv += ["-i", str(path)]
    argv += [
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
    ]
    if any_audio:
        argv += ["-map", "[aout]", *_AUDIO_ARGS]
    argv += [
        *_VIDEO_ARGS,
        *_FASTSTART,
        str(out_path),
    ]
    _run_ffmpeg_or_raise(argv)
