"""FFmpeg discovery + wrapper checks (D-004, D-008).

Run: venv\\Scripts\\python.exe tests\\test_config_ffmpeg.py
Exits 0 when all checks pass, 1 otherwise. No pytest dependency.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent / "src"))

from video_editor import config
from video_editor.config import ToolchainError, get_toolchain
from video_editor.media import ffmpeg as runner
from video_editor.media.ffmpeg import FFmpegError

RESULTS: list[tuple[str, str, str]] = []


def record(name: str, fn) -> None:
    try:
        detail = fn()
    except AssertionError as exc:
        RESULTS.append((name, "FAIL", str(exc)))
        return
    except Exception as exc:  # noqa: BLE001 - test harness
        RESULTS.append((name, "FAIL", f"unexpected {type(exc).__name__}: {exc}"))
        return
    RESULTS.append((name, "PASS", detail or ""))


def check_discovery() -> str:
    toolchain = get_toolchain()
    assert Path(toolchain.ffmpeg).is_file(), toolchain.ffmpeg
    assert Path(toolchain.ffprobe).is_file(), toolchain.ffprobe
    return f"ffmpeg={toolchain.ffmpeg}"


def check_env_override_bad() -> str:
    old = os.environ.get(config.ENV_FFMPEG)
    os.environ[config.ENV_FFMPEG] = r"D:\definitely\not\here\ffmpeg.exe"
    try:
        try:
            get_toolchain()
        except ToolchainError:
            pass
        else:
            raise AssertionError("expected ToolchainError for bogus env override")
    finally:
        _restore(config.ENV_FFMPEG, old)
    return "bogus env override rejected"


def check_env_override_good() -> str:
    real = shutil.which("ffmpeg")
    if not real:
        return "SKIPPED (ffmpeg not on PATH)"
    old = os.environ.get(config.ENV_FFMPEG)
    os.environ[config.ENV_FFMPEG] = real
    try:
        toolchain = get_toolchain()
        assert toolchain.ffmpeg == real, toolchain.ffmpeg
    finally:
        _restore(config.ENV_FFMPEG, old)
    return "env override honored"


def check_version() -> str:
    toolchain = get_toolchain()
    version = runner.tool_version(toolchain.ffmpeg)
    assert version.startswith("ffmpeg version"), version
    return version[:60]


def check_error_tail() -> str:
    missing = str(TESTS_DIR / "___definitely_missing.mp4")
    try:
        runner.run_ffprobe(
            ["-v", "error", "-i", missing, "-print_format", "json", "-show_format"]
        )
    except FFmpegError as exc:
        assert exc.returncode not in (0, None), exc.returncode
        tail = (exc.stderr_tail or "")[:40]
        return f"rc={exc.returncode}, tail={tail!r}"
    raise AssertionError("expected FFmpegError for missing input")


def check_timeout() -> str:
    try:
        runner.run(
            sys.executable, ["-c", "import time; time.sleep(8)"], timeout=2
        )
    except FFmpegError as exc:
        assert "timed out" in str(exc), exc
        return "timeout enforced"
    raise AssertionError("expected FFmpegError on timeout")


def _restore(var: str, old: str | None) -> None:
    if old is None:
        os.environ.pop(var, None)
    else:
        os.environ[var] = old


def main() -> int:
    for name, fn in [
        ("discovery", check_discovery),
        ("env_override_bad", check_env_override_bad),
        ("env_override_good", check_env_override_good),
        ("version", check_version),
        ("error_tail", check_error_tail),
        ("timeout", check_timeout),
    ]:
        record(name, fn)

    width = max(len(name) for name, _, _ in RESULTS)
    failures = 0
    for name, status, detail in RESULTS:
        line = f"{name.ljust(width)}  {status}"
        if detail:
            line += f"  ({detail})"
        print(line)
        if status == "FAIL":
            failures += 1
    print(f"\n{len(RESULTS) - failures}/{len(RESULTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
