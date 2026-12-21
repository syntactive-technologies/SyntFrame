"""M4 crop/preview-tool tests: fixture generation + in-process tool calls.

Creates one synthetic clip under input/footage/ (320x240@25 with a 440 Hz
sine), then drives crop_video and preview_frames through
``create_server()`` + ``MCPServer.call_tool`` (no transport needed). Every
fixture and every output produced by the run is removed on exit so the
project tree stays clean.

Run: venv\\Scripts\\python.exe tests\\test_crop_preview.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mcp.server.mcpserver.exceptions import ToolError

from video_editor import asset_registry, project
from video_editor.media import ffmpeg as runner
from video_editor.media import probe as probe_mod
from video_editor.server import create_server

RESULTS: list[tuple[str, str, str]] = []

FIXTURE_A = "___fx_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_PATHS = {"a": project.FOOTAGE_DIR / FIXTURE_A}
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"

# Outputs produced by the run; removed on exit.
OUT_CROP_DEFAULT = "___fx_a_cropped.mp4"
OUT_CROP_SCALE = "___fx_crop_scale.mp4"
OUT_CROP_OVERWRITE = "___fx_crop_overwrite.mp4"
OUT_PREVIEW_DEFAULT = "___fx_a_preview.png"
OUT_PREVIEW_GRID = "___fx_preview_grid.png"
OUT_PREVIEW_COLS = "___fx_preview_cols.png"
OUT_PREVIEW_CLAMP = "___fx_preview_clamp.png"
PRODUCED_OUTPUTS = [
    OUT_CROP_DEFAULT,
    OUT_CROP_SCALE,
    OUT_CROP_OVERWRITE,
    OUT_PREVIEW_DEFAULT,
    OUT_PREVIEW_GRID,
    OUT_PREVIEW_COLS,
    OUT_PREVIEW_CLAMP,
]

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def create_fixtures() -> None:
    """Generate the fixture clip (audio + video)."""
    project.ensure_project_dirs()
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
            str(FIXTURE_PATHS["a"]),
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


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


def video_dims(name: str) -> tuple[int, int]:
    summary = probe_out(name)
    video = summary["video"][0]
    return video["width"], video["height"]


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def test_fixture_creation() -> None:
    try:
        create_fixtures()
    except runner.FFmpegError as exc:
        record("fixtures_created", False, f"{exc} {exc.stderr_tail or ''}")
        return
    path = FIXTURE_PATHS["a"]
    record("fixtures_created", path.stat().st_size > 0, str(path.stat().st_size))


# ---------------------------------------------------------------------------
# crop_video
# ---------------------------------------------------------------------------


def test_crop_default_name(server) -> None:
    payload = call(
        server,
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": 80, "y": 60, "width": 160, "height": 120},
    )
    out_path = project.OUTPUT_DIR / OUT_CROP_DEFAULT
    is_mp4 = out_path.is_file() and out_path.stat().st_size > 0
    dims = video_dims(OUT_CROP_DEFAULT) if is_mp4 else (0, 0)
    has_audio = bool(probe_out(OUT_CROP_DEFAULT)["audio"]) if is_mp4 else False
    crop = payload.get("crop") or {}
    record(
        "crop_default_name",
        is_mp4 and dims == (160, 120) and has_audio
        and payload["output"] == f"output/{OUT_CROP_DEFAULT}"
        and crop == {"x": 80, "y": 60, "width": 160, "height": 120},
        f"dims={dims} audio={has_audio} crop={crop}",
    )


def test_crop_with_rescale(server) -> None:
    call(
        server,
        "crop_video",
        {
            "input": FIXTURE_A_POSIX,
            "x": 0, "y": 0, "width": 160, "height": 120,
            "scale_width": 320,
            "output_name": OUT_CROP_SCALE,
        },
    )
    dims = video_dims(OUT_CROP_SCALE)
    record(
        "crop_with_rescale",
        dims == (320, 240),
        f"dims={dims}",
    )


def test_crop_out_of_bounds(server) -> None:
    text = call_expect_error(
        server,
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": 200, "y": 100, "width": 200, "height": 200},
    )
    record("crop_out_of_bounds", "does not fit" in text, _first(text))


def test_crop_negative_offset(server) -> None:
    text = call_expect_error(
        server,
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": -1, "y": 0, "width": 100, "height": 100},
    )
    record("crop_negative_offset", ">= 0" in text, _first(text))


def test_crop_fractional_dimension(server) -> None:
    text = call_expect_error(
        server,
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": 0, "y": 0, "width": 100.5, "height": 100},
    )
    record("crop_fractional_dimension", "whole number" in text, _first(text))


def test_crop_missing_input(server) -> None:
    text = call_expect_error(
        server,
        "crop_video",
        {"input": "input/footage/___nope.mp4", "x": 0, "y": 0, "width": 100, "height": 100},
    )
    record("crop_missing_input", "not an existing file" in text, _first(text))


def test_crop_refuses_overwrite(server) -> None:
    args = {
        "input": FIXTURE_A_POSIX, "x": 0, "y": 0, "width": 100, "height": 100,
        "output_name": OUT_CROP_OVERWRITE,
    }
    call(server, "crop_video", args)
    text = call_expect_error(server, "crop_video", args)
    record("crop_refuses_overwrite", "already exists" in text, _first(text))


# ---------------------------------------------------------------------------
# preview_frames
# ---------------------------------------------------------------------------


def test_preview_single(server) -> None:
    payload = call(
        server,
        "preview_frames",
        {"input": FIXTURE_A_POSIX, "timestamps": [0.5], "tile_width": 160},
    )
    out_path = project.OUTPUT_DIR / OUT_PREVIEW_DEFAULT
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    dims = video_dims(OUT_PREVIEW_DEFAULT) if is_png else (0, 0)
    record(
        "preview_single",
        is_png and dims == (160, 120)
        and payload["output"] == f"output/{OUT_PREVIEW_DEFAULT}"
        and payload["columns"] == 1 and payload["rows"] == 1
        and payload["clamped_to_duration"] is False,
        f"dims={dims}",
    )


def test_preview_grid(server) -> None:
    payload = call(
        server,
        "preview_frames",
        {
            "input": FIXTURE_A_POSIX,
            "timestamps": [0.2, 0.8, 1.4],
            "tile_width": 160,
            "columns": 2,
            "output_name": OUT_PREVIEW_GRID,
        },
    )
    dims = video_dims(OUT_PREVIEW_GRID)
    record(
        "preview_grid",
        dims == (320, 240) and payload["columns"] == 2 and payload["rows"] == 2,
        f"dims={dims} cols={payload['columns']} rows={payload['rows']}",
    )


def test_preview_default_columns(server) -> None:
    payload = call(
        server,
        "preview_frames",
        {
            "input": FIXTURE_A_POSIX,
            "timestamps": [0.1, 0.4, 0.7, 1.0, 1.3],
            "tile_width": 160,
            "output_name": OUT_PREVIEW_COLS,
        },
    )
    dims = video_dims(OUT_PREVIEW_COLS)
    record(
        "preview_default_columns",
        dims == (640, 240) and payload["columns"] == 4 and payload["rows"] == 2,
        f"dims={dims} cols={payload['columns']} rows={payload['rows']}",
    )


def test_preview_clamps_to_duration(server) -> None:
    payload = call(
        server,
        "preview_frames",
        {
            "input": FIXTURE_A_POSIX,
            "timestamps": [0.5, 99.0],
            "tile_width": 160,
            "output_name": OUT_PREVIEW_CLAMP,
        },
    )
    record(
        "preview_clamps_to_duration",
        payload["clamped_to_duration"] is True
        and payload["timestamps"][1] <= 2.0,
        f"timestamps={payload['timestamps']}",
    )


def test_preview_empty_timestamps(server) -> None:
    text = call_expect_error(
        server, "preview_frames", {"input": FIXTURE_A_POSIX, "timestamps": []}
    )
    record("preview_empty_timestamps", "non-empty" in text, _first(text))


def test_preview_negative_timestamp(server) -> None:
    text = call_expect_error(
        server, "preview_frames", {"input": FIXTURE_A_POSIX, "timestamps": [-1.0]}
    )
    record("preview_negative_timestamp", ">= 0" in text, _first(text))


def test_preview_zero_columns(server) -> None:
    text = call_expect_error(
        server,
        "preview_frames",
        {"input": FIXTURE_A_POSIX, "timestamps": [0.5], "columns": 0},
    )
    record("preview_zero_columns", ">= 1" in text, _first(text))


def test_preview_missing_input(server) -> None:
    text = call_expect_error(
        server,
        "preview_frames",
        {"input": "input/footage/___nope.mp4", "timestamps": [0.5]},
    )
    record("preview_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------


def main() -> int:
    server = create_server()
    # Isolate the registry so test renders don't pollute the real
    # .registry/assets.json (matches test_asset_registry's approach).
    tmp_dir = project.PROJECT_ROOT / ".registry-test"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True)
    orig_dir = asset_registry.REGISTRY_DIR
    orig_file = asset_registry.REGISTRY_FILE
    asset_registry.REGISTRY_DIR = tmp_dir
    asset_registry.REGISTRY_FILE = tmp_dir / "assets.json"
    try:
        test_fixture_creation()
        test_crop_default_name(server)
        test_crop_with_rescale(server)
        test_crop_out_of_bounds(server)
        test_crop_negative_offset(server)
        test_crop_fractional_dimension(server)
        test_crop_missing_input(server)
        test_crop_refuses_overwrite(server)
        test_preview_single(server)
        test_preview_grid(server)
        test_preview_default_columns(server)
        test_preview_clamps_to_duration(server)
        test_preview_empty_timestamps(server)
        test_preview_negative_timestamp(server)
        test_preview_zero_columns(server)
        test_preview_missing_input(server)
    finally:
        asset_registry.REGISTRY_DIR = orig_dir
        asset_registry.REGISTRY_FILE = orig_file
        shutil.rmtree(tmp_dir, ignore_errors=True)
        for path in FIXTURE_PATHS.values():
            path.unlink(missing_ok=True)
        for name in PRODUCED_OUTPUTS:
            (project.OUTPUT_DIR / name).unlink(missing_ok=True)
    failures = [item for item in RESULTS if item[1] != "PASS"]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
