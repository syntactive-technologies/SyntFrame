"""FFmpeg/ffprobe executable discovery (DECISIONS.md D-008).

Order: environment override (``VIDEO_EDITOR_FFMPEG`` / ``VIDEO_EDITOR_FFPROBE``),
then PATH. Resolution is lazy so the server can start and report a degraded
toolchain instead of crashing when FFmpeg is missing.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

ENV_FFMPEG = "VIDEO_EDITOR_FFMPEG"
ENV_FFPROBE = "VIDEO_EDITOR_FFPROBE"


class ToolchainError(RuntimeError):
    """FFmpeg/ffprobe could not be located."""


@dataclass(frozen=True)
class Toolchain:
    ffmpeg: str
    ffprobe: str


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
        f"{name} was not found on PATH; set {env_var} to its full path"
    )


def get_toolchain() -> Toolchain:
    """Locate ffmpeg and ffprobe (env overrides first, then PATH)."""
    return Toolchain(
        ffmpeg=_resolve_one("ffmpeg", ENV_FFMPEG),
        ffprobe=_resolve_one("ffprobe", ENV_FFPROBE),
    )
