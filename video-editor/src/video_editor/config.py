"""FFmpeg/ffprobe executable discovery (DECISIONS.md D-008).

Order: environment override (``VIDEO_EDITOR_FFMPEG`` / ``VIDEO_EDITOR_FFPROBE``),
then PATH. Resolution is lazy so the server can start and report a degraded
toolchain instead of crashing when FFmpeg is missing.
"""

from __future__ import annotations

import math
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

ENV_FFMPEG = "VIDEO_EDITOR_FFMPEG"
ENV_FFPROBE = "VIDEO_EDITOR_FFPROBE"
ENV_EDIT_TIMEOUT = "VIDEO_EDITOR_EDIT_TIMEOUT"

# Generous default: renders are re-encodes and long inputs can take a while.
DEFAULT_EDIT_TIMEOUT = 600.0


class ToolchainError(RuntimeError):
    """FFmpeg/ffprobe could not be located."""


@dataclass(frozen=True)
class Toolchain:
    ffmpeg: str
    ffprobe: str


def _install_hint() -> str:
    """How to get FFmpeg on this system; the README has the same commands."""
    if sys.platform == "win32":
        return "winget install Gyan.FFmpeg"
    if sys.platform == "darwin":
        return "brew install ffmpeg-full && brew link --force ffmpeg-full"
    return "sudo apt install ffmpeg fontconfig (on Debian or Ubuntu)"


def _resolve_one(name: str, env_var: str) -> str:
    override = os.environ.get(env_var)
    if override:
        path = Path(override)
        if path.is_file():
            return str(path)
        raise ToolchainError(
            f"{env_var} is set to {override!r}, but that file does not exist"
        )
    found = shutil.which(name)
    if found:
        return found
    raise ToolchainError(
        f"{name} was not found on PATH. To install FFmpeg, run: "
        f"{_install_hint()}. Then restart the MCP host. If it is already "
        f"installed, set {env_var} to the full path of {name}"
    )


def get_toolchain() -> Toolchain:
    """Locate ffmpeg and ffprobe (env overrides first, then PATH)."""
    return Toolchain(
        ffmpeg=_resolve_one("ffmpeg", ENV_FFMPEG),
        ffprobe=_resolve_one("ffprobe", ENV_FFPROBE),
    )


def get_edit_timeout() -> float:
    """Seconds allowed per render (D-008 env override).

    Returns :data:`DEFAULT_EDIT_TIMEOUT` unless ``VIDEO_EDITOR_EDIT_TIMEOUT``
    is set, in which case it must be a finite number of seconds greater than
    zero; otherwise :class:`ToolchainError` is raised. Lazy like toolchain
    discovery so an invalid value surfaces at render time with an actionable
    message instead of at import time.
    """
    override = os.environ.get(ENV_EDIT_TIMEOUT)
    if not override:
        return DEFAULT_EDIT_TIMEOUT
    try:
        value = float(override)
    except ValueError:
        raise ToolchainError(
            f"{ENV_EDIT_TIMEOUT} is set to {override!r}, which is not a "
            "number of seconds"
        ) from None
    if not math.isfinite(value) or value <= 0:
        raise ToolchainError(
            f"{ENV_EDIT_TIMEOUT} is set to {override!r}, which must be a "
            "finite number of seconds greater than 0"
        )
    return value
