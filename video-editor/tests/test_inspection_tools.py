"""M3 inspection-tool tests: fixture generation + in-process tool calls.

Creates a small synthetic clip under input/footage/, then drives the tools
through ``create_server()`` + ``MCPServer.call_tool`` (no transport needed).
Removes the fixture on exit so the project tree stays clean.

Run: venv\\Scripts\\python.exe tests\\test_inspection_tools.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mcp.server.mcpserver.exceptions import ToolError

from video_editor import project
from video_editor.media import ffmpeg as runner
from video_editor.server import create_server

RESULTS: list[tuple[str, str, str]] = []

FIXTURE_NAME = "___test_fixture.mp4"
FIXTURE_PATH = project.FOOTAGE_DIR / FIXTURE_NAME
FIXTURE_POSIX = f"input/footage/{FIXTURE_NAME}"


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def create_fixture() -> None:
    """Generate a 2 s, 320x240, 25 fps clip with a 440 Hz sine track."""
    project.ensure_project_dirs()
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
            str(FIXTURE_PATH),
        ],
        timeout=120,
    )


def call(server, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Call *name* in-process and return its JSON payload."""
    result = asyncio.run(server.call_tool(name, args))
    if result.is_error:
        raise AssertionError(f"{name} reported an error: {result.content}")
    return json.loads(result.content[0].text)


def call_expect_error(server, name: str, args: dict[str, Any]) -> str:
    """Call *name* in-process, expecting an anticipated failure; return text."""
    try:
        result = asyncio.run(server.call_tool(name, args))
    except ToolError as exc:
        return str(exc)
    if getattr(result, "is_error", False):
        return "\n".join(
            item.text
            for item in result.content
            if getattr(item, "type", "") == "text"
        )
    raise AssertionError(f"{name} unexpectedly succeeded: {result}")


def test_fixture_creation() -> None:
    try:
        create_fixture()
    except runner.FFmpegError as exc:
        record("fixture_created", False, f"{exc} {exc.stderr_tail or ''}")
        return
    size = FIXTURE_PATH.stat().st_size if FIXTURE_PATH.is_file() else 0
    record("fixture_created", size > 0, f"{size} bytes")


def test_list_all(server) -> None:
    payload = call(server, "list_input_files", {})
    paths = [item["path"] for item in payload["files"]]
    fixture_entry = next(
        (item for item in payload["files"] if item["path"] == FIXTURE_POSIX), None
    )
    ok = (
        payload["category"] == "all"
        and payload["count"] == len(paths)
        and paths == sorted(paths)
        and fixture_entry is not None
        and fixture_entry["extension"] == ".mp4"
        and fixture_entry["size_bytes"] > 0
    )
    record("list_input_files_all", ok, f"{payload['count']} files")


def test_list_category(server) -> None:
    payload = call(server, "list_input_files", {"category": "footage"})
    paths = [item["path"] for item in payload["files"]]
    ok = (
        payload["category"] == "footage"
        and all(p.startswith("input/footage/") for p in paths)
        and FIXTURE_POSIX in paths
    )
    record("list_input_files_category_footage", ok, f"{len(paths)} files")

    payload = call(server, "list_input_files", {"category": "images"})
    ok = (
        payload["category"] == "images"
        and all(
            item["path"].startswith("input/resources/images/")
            for item in payload["files"]
        )
    )
    record("list_input_files_category_images", ok, f"{payload['count']} files")


def test_list_bad_category(server) -> None:
    text = call_expect_error(server, "list_input_files", {"category": "videos"})
    record("list_input_files_bad_category", "unknown category" in text, _first(text))


def test_media_info(server) -> None:
    payload = call(server, "get_media_info", {"path": FIXTURE_POSIX})
    fmt = payload["format"]
    video = payload["video"][0] if payload["video"] else {}
    audio = payload["audio"][0] if payload["audio"] else {}
    duration = fmt.get("duration_seconds")
    ok = (
        payload["path"] == FIXTURE_POSIX
        and payload["size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.3
        and video.get("codec") == "h264"
        and video.get("width") == 320
        and video.get("height") == 240
        and video.get("fps") == 25.0
        and audio.get("codec") == "aac"
        and (audio.get("sample_rate_hz") or 0) > 0
    )
    record(
        "get_media_info_fixture",
        ok,
        json.dumps(
            {
                "duration": duration,
                "video": video,
                "audio": audio,
            }
        ),
    )


def test_media_info_traversal(server) -> None:
    text = call_expect_error(server, "get_media_info", {"path": "../secrets.mp4"})
    record("get_media_info_traversal", "escapes" in text, _first(text))

    text = call_expect_error(server, "get_media_info", {"path": "README.md"})
    record("get_media_info_outside_input", "must live inside" in text, _first(text))


def test_media_info_missing(server) -> None:
    text = call_expect_error(
        server, "get_media_info", {"path": "input/footage/no_such_file.mp4"}
    )
    record("get_media_info_missing", "not an existing file" in text, _first(text))


def test_project_status(server) -> None:
    payload = call(server, "get_project_status", {})
    toolchain = payload["toolchain"]
    inputs = payload["inputs"]
    ok = (
        payload["server"]["name"] == "video-editor"
        and payload["server"]["version"] == "0.1.0"
        and payload["project_root"] == str(project.PROJECT_ROOT)
        and all(payload["directories"].values())
        and toolchain["status"] == "ok"
        and toolchain["ffmpeg"].startswith("ffmpeg version")
        and toolchain["ffprobe"].startswith("ffprobe version")
        and inputs["footage"] >= 1
        and isinstance(payload["outputs"], list)
        and bool(payload["generated_at"])
    )
    record("get_project_status", ok, json.dumps({"toolchain": toolchain, "inputs": inputs}))


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def main() -> int:
    project.ensure_project_dirs()
    server = create_server()
    try:
        test_fixture_creation()
        test_list_all(server)
        test_list_category(server)
        test_list_bad_category(server)
        test_media_info(server)
        test_media_info_traversal(server)
        test_media_info_missing(server)
        test_project_status(server)
    finally:
        FIXTURE_PATH.unlink(missing_ok=True)
    failures = [item for item in RESULTS if item[1] != "PASS"]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
