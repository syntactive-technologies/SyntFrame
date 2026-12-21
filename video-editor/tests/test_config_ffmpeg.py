"""FFmpeg discovery + wrapper checks (D-004, D-008).

Run: pytest tests/test_config_ffmpeg.py
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from video_editor import config, project
from video_editor.config import ToolchainError, get_toolchain
from video_editor.media import ffmpeg as runner
from video_editor.media.ffmpeg import FFmpegError


def test_discovery() -> None:
    toolchain = get_toolchain()
    assert Path(toolchain.ffmpeg).is_file(), toolchain.ffmpeg
    assert Path(toolchain.ffprobe).is_file(), toolchain.ffprobe


def test_env_override_bad(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.ENV_FFMPEG, r"D:\definitely\not\here\ffmpeg.exe")
    with pytest.raises(ToolchainError):
        get_toolchain()


def test_env_override_good(monkeypatch: pytest.MonkeyPatch) -> None:
    real = shutil.which("ffmpeg")
    if not real:
        pytest.skip("ffmpeg not on PATH")
    monkeypatch.setenv(config.ENV_FFMPEG, real)
    toolchain = get_toolchain()
    assert toolchain.ffmpeg == real, toolchain.ffmpeg


def test_version() -> None:
    toolchain = get_toolchain()
    version = runner.tool_version(toolchain.ffmpeg)
    assert version.startswith("ffmpeg version"), version


def test_error_tail() -> None:
    missing = str(project.PROJECT_ROOT / "___definitely_missing.mp4")
    with pytest.raises(FFmpegError) as exc_info:
        runner.run_ffprobe(
            ["-v", "error", "-i", missing, "-print_format", "json", "-show_format"]
        )
    exc = exc_info.value
    assert exc.returncode not in (0, None), exc.returncode


def test_timeout() -> None:
    with pytest.raises(FFmpegError, match="timed out"):
        runner.run(
            sys.executable, ["-c", "import time; time.sleep(8)"], timeout=2
        )