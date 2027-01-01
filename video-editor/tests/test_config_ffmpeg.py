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


@pytest.mark.parametrize(
    ("platform", "command"),
    [
        ("win32", "winget install Gyan.FFmpeg"),
        ("darwin", "brew install ffmpeg-full && brew link --force ffmpeg-full"),
        ("linux", "sudo apt install ffmpeg fontconfig"),
    ],
)
def test_missing_says_how_to_install(
    monkeypatch: pytest.MonkeyPatch, platform: str, command: str
) -> None:
    monkeypatch.delenv(config.ENV_FFMPEG, raising=False)
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    monkeypatch.setattr(config.sys, "platform", platform)
    monkeypatch.setattr(config, "installed_dir", lambda: Path("nowhere"))
    with pytest.raises(ToolchainError) as exc_info:
        get_toolchain()
    message = str(exc_info.value)
    assert command in message and config.ENV_FFMPEG in message, message
    assert ("--install-ffmpeg" in message) == (platform != "darwin"), message
    readme = Path(__file__).resolve().parents[2] / "README.md"
    assert f"`{command}`" in readme.read_text(encoding="utf-8")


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


def test_shared_audio_args_encode_sound_after_silence() -> None:
    """FFmpeg 9.1's default AAC coder never finishes on this input at 192k."""
    from video_editor.tools import common

    runner.run_ffmpeg(
        [
            "-v", "error", "-f", "lavfi",
            "-i", "sine=f=440:r=48000:d=2,adelay=1000:all=1",
            *common._AUDIO_ARGS, "-f", "null", "-",
        ],
        timeout=20,
    )


def test_edit_timeout_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config.ENV_EDIT_TIMEOUT, raising=False)
    assert config.get_edit_timeout() == 600.0


def test_edit_timeout_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.ENV_EDIT_TIMEOUT, "900")
    assert config.get_edit_timeout() == 900.0
    monkeypatch.setenv(config.ENV_EDIT_TIMEOUT, "72.5")
    assert config.get_edit_timeout() == 72.5


@pytest.mark.parametrize("value", ["0", "-5", "abc", "inf", "nan"])
def test_edit_timeout_invalid(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(config.ENV_EDIT_TIMEOUT, value)
    with pytest.raises(ToolchainError):
        config.get_edit_timeout()


def test_edit_timeout_invalid_surfaces_as_tool_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    from video_editor.tools import common

    monkeypatch.setenv(config.ENV_EDIT_TIMEOUT, "abc")
    with pytest.raises(ToolError, match=config.ENV_EDIT_TIMEOUT):
        common._run_ffmpeg_or_raise(["-version"])