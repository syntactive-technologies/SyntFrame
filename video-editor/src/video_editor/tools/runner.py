"""FFmpeg/ffprobe subprocess runner for the tools package.

Thin re-export of :mod:`video_editor.media.ffmpeg` — the single FFmpeg
subprocess entry point (DECISIONS.md D-001, D-004). Kept as a module named
``runner`` so callers can write ``from video_editor.tools import runner``
and use ``runner.run_ffmpeg(argv, timeout=...)`` / ``runner.run_ffprobe(...)``
without depending on the ``media`` package layout. No logic lives here;
every call is forwarded unchanged, so timeouts, ``CREATE_NO_WINDOW``
handling, and :class:`FFmpegError` behaviour are identical to the
canonical implementation.
"""

from __future__ import annotations

from ..media.ffmpeg import (
    FFmpegError,
    error_message,
    run,
    run_ffmpeg,
    run_ffprobe,
    tool_version,
)

__all__ = [
    "FFmpegError",
    "error_message",
    "run",
    "run_ffmpeg",
    "run_ffprobe",
    "tool_version",
]
