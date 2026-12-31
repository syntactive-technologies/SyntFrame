"""Audio analysis tool: analyze_audio.

Read-only: any input media file (music, sound effect, or a video's audio
track) is decoded to mono 16-bit PCM with FFmpeg and analyzed in pure Python
(DECISIONS.md D-008) by :mod:`video_editor.media.audio_analysis`. Anticipated
failures — path-safety violations, missing files, media without an audio
track, FFmpeg problems — are raised as ``ToolError`` (D-004).

The decoded PCM lives in a transient scratch directory (system temp, falling
back to the git-ignored ``<project>/.tmp``) and is always deleted, so nothing
is ever written to ``output/``.
"""

from __future__ import annotations

import array
import tempfile
import uuid
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import project
from ..media import audio_analysis
from .common import _rel, _resolve_input, _run_ffmpeg_or_raise


def register(server: MCPServer) -> None:
    """Register the analysis tools on *server* (called from create_server)."""

    @server.tool(
        name="analyze_audio",
        title="Analyze audio",
        description=(
            "Analyze the audio track of any input media file (music, sound "
            "effect, or a video's audio) and report its duration, an estimated "
            "tempo in BPM (with confidence, beat period, and first-beat "
            "offset), detected onsets (time and relative strength), and a "
            "loudness profile in half-second bins. Read-only: nothing is "
            "written to output/. The path must live under input/footage/, "
            "input/resources/<category>/, or output/ (earlier renders chain "
            "in); files without an audio track are "
            "rejected."
        ),
    )
    def analyze_audio(path: str) -> dict[str, Any]:
        resolved = _resolve_input(path)
        pcm_path = _decode_to_pcm(resolved)
        try:
            samples = _read_pcm(pcm_path)
        finally:
            _cleanup_pcm(pcm_path)
        analysis = audio_analysis.analyze_pcm(samples, audio_analysis.ANALYSIS_SAMPLE_RATE)
        return {"input": _rel(resolved), **analysis}


def _decode_to_pcm(source: Path) -> Path:
    """Decode *source*'s first audio stream to mono 16-bit PCM at the
    analysis rate; returns the transient PCM path (caller must delete it).

    FFmpeg fails on inputs without an audio stream, which surfaces as a
    ToolError with FFmpeg's message (D-004)."""
    pcm_path = _scratch_dir() / f"analyze_{uuid.uuid4().hex}.pcm"
    _run_ffmpeg_or_raise(
        [
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-i", str(source),
            "-vn",  # drop video; audio only
            # Silence where the file has no sound yet, so that a position in
            # the PCM is the same time in the file.
            "-af", "aresample=async=1:first_pts=0",
            "-ac", "1",  # mono
            "-ar", str(audio_analysis.ANALYSIS_SAMPLE_RATE),
            "-f", "s16le",
            "-acodec", "pcm_s16le",
            str(pcm_path),
        ]
    )
    if not pcm_path.is_file():
        # FFmpeg exited 0 but produced nothing: treat as a decode failure.
        raise OSError(f"FFmpeg produced no PCM data for {source}")
    return pcm_path


def _scratch_dir() -> Path:
    """Writable directory for transient PCM files.

    Prefers the system temp directory and falls back to ``<project>/.tmp``
    (git-ignored) when that is not writable — the same strategy the caption
    tools use for confined environments. Raises ``ToolError`` when neither
    location accepts files."""
    candidates: tuple[Path, ...] = (
        Path(tempfile.gettempdir()),
        project.PROJECT_ROOT / ".tmp",
    )
    for root in candidates:
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / ".probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return root
        except OSError:
            continue
    raise ToolError("no writable temporary directory available for PCM decoding")


def _read_pcm(pcm_path: Path) -> array.array:
    """Read the PCM file into an ``array('h')`` (native-endian s16le)."""
    data = pcm_path.read_bytes()
    # s16le matches the native byte order on every platform this runs on;
    # frombytes on a big-endian host would need a manual swap, so guard it.
    import sys

    if sys.byteorder != "little":
        swapped = array.array("h")
        swapped.frombytes(data)
        swapped.byteswap()
        return swapped
    samples = array.array("h")
    samples.frombytes(data)
    return samples


def _cleanup_pcm(pcm_path: Path) -> None:
    try:
        pcm_path.unlink(missing_ok=True)
    except OSError:
        pass  # transient scratch file; a cleanup failure must not fail the tool
