"""FFmpeg/ffprobe subprocess wrapper (DECISIONS.md D-001, D-004).

Every FFmpeg call goes through here: argv lists only (never shell strings,
``shell=False``), a hard timeout, ``CREATE_NO_WINDOW`` on Windows so headless
hosts stay clean, and exit-code checking that turns failures into
:class:`FFmpegError` carrying a bounded stderr tail — actionable, never a raw
dump.
"""

from __future__ import annotations

import os
import subprocess

from ..config import get_toolchain

# Keep error messages actionable but bounded (D-004).
STDERR_TAIL_BYTES = 2000

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class FFmpegError(RuntimeError):
    """An FFmpeg/ffprobe invocation failed."""

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        stderr_tail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr_tail = stderr_tail


def run(exe: str, args: list[str], *, timeout: float = 120.0) -> str:
    """Run ``exe args`` and return stdout; raise :class:`FFmpegError` on failure."""
    argv = [exe, *args]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(f"{_label(exe)} timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise FFmpegError(f"could not run {_label(exe)}: {exc}") from exc
    if proc.returncode != 0:
        tail = _tail(proc.stderr or "")
        raise FFmpegError(
            f"{_label(exe)} exited with code {proc.returncode}",
            returncode=proc.returncode,
            stderr_tail=tail or None,
        )
    return proc.stdout or ""


def run_ffmpeg(args: list[str], *, timeout: float = 300.0) -> str:
    """Run the discovered ffmpeg with *args* (without the executable path)."""
    return run(get_toolchain().ffmpeg, args, timeout=timeout)


def run_ffprobe(args: list[str], *, timeout: float = 60.0) -> str:
    """Run the discovered ffprobe with *args* (without the executable path)."""
    return run(get_toolchain().ffprobe, args, timeout=timeout)


def error_message(exc: FFmpegError) -> str:
    """Actionable message for *exc*: exit status plus the bounded stderr tail (D-004)."""
    message = str(exc)
    if exc.stderr_tail:
        message = f"{message}\n--- stderr (tail) ---\n{exc.stderr_tail}"
    return message


def tool_version(exe: str, flag: str = "-version") -> str:
    """First line of ``exe -version`` — used by the startup self-check."""
    output = run(exe, [flag], timeout=30)
    first = output.strip().splitlines()
    return first[0].strip() if first else "(no output)"


def _label(exe: str) -> str:
    return os.path.basename(exe) or exe


def _tail(text: str) -> str:
    text = text.strip()
    if len(text) <= STDERR_TAIL_BYTES:
        return text
    return "..." + text[-STDERR_TAIL_BYTES:]
