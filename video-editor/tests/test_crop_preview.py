"""M4 crop/preview-tool tests: fixture generation + in-process tool calls.

Creates one synthetic clip under input/footage/ (320x240@25 with a 440 Hz
sine), then drives crop_video and preview_frames through the in-process MCP
server. Isolation and fixture generation come from the shared conftest
fixtures (``project_root``, ``media``, ``server``, ``call``, ``call_error``);
outputs land in the session's temporary project tree and are discarded with
it.

Run: pytest tests/test_crop_preview.py
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod

FIXTURE_A = "___fx_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"

# Outputs produced by the suite (they persist for the session in the
# isolated output dir).
OUT_CROP_DEFAULT = "___fx_a_cropped.mp4"
OUT_CROP_SCALE = "___fx_crop_scale.mp4"
OUT_CROP_OVERWRITE = "___fx_crop_overwrite.mp4"
OUT_PREVIEW_DEFAULT = "___fx_a_preview.png"
OUT_PREVIEW_GRID = "___fx_preview_grid.png"
OUT_PREVIEW_COLS = "___fx_preview_cols.png"
OUT_PREVIEW_CLAMP = "___fx_preview_clamp.png"

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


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


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the fixture clip (audio + video)."""
    return {
        "a": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIXTURE_A,
        ),
    }


def test_fixture_creation(clips: dict[str, Path]) -> None:
    path = clips["a"]
    assert path.stat().st_size > 0, str(path.stat().st_size)


# ---------------------------------------------------------------------------
# crop_video
# ---------------------------------------------------------------------------


def test_crop_default_name(call, clips) -> None:
    payload = call(
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": 80, "y": 60, "width": 160, "height": 120},
    )
    out_path = project.OUTPUT_DIR / OUT_CROP_DEFAULT
    is_mp4 = out_path.is_file() and out_path.stat().st_size > 0
    dims = video_dims(OUT_CROP_DEFAULT) if is_mp4 else (0, 0)
    has_audio = bool(probe_out(OUT_CROP_DEFAULT)["audio"]) if is_mp4 else False
    crop = payload.get("crop") or {}
    assert (
        is_mp4 and dims == (160, 120) and has_audio
        and payload["output"] == f"output/{OUT_CROP_DEFAULT}"
        and crop == {"x": 80, "y": 60, "width": 160, "height": 120}
    ), f"dims={dims} audio={has_audio} crop={crop}"


def test_crop_with_rescale(call, clips) -> None:
    call(
        "crop_video",
        {
            "input": FIXTURE_A_POSIX,
            "x": 0, "y": 0, "width": 160, "height": 120,
            "scale_width": 320,
            "output_name": OUT_CROP_SCALE,
        },
    )
    dims = video_dims(OUT_CROP_SCALE)
    assert dims == (320, 240), f"dims={dims}"


def test_crop_out_of_bounds(call, call_error, clips) -> None:
    text = call_error(
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": 200, "y": 100, "width": 200, "height": 200},
    )
    assert "does not fit" in text, _first(text)


def test_crop_negative_offset(call, call_error, clips) -> None:
    text = call_error(
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": -1, "y": 0, "width": 100, "height": 100},
    )
    assert ">= 0" in text, _first(text)


def test_crop_fractional_dimension(call, call_error, clips) -> None:
    text = call_error(
        "crop_video",
        {"input": FIXTURE_A_POSIX, "x": 0, "y": 0, "width": 100.5, "height": 100},
    )
    assert "whole number" in text, _first(text)


def test_crop_missing_input(call, call_error) -> None:
    text = call_error(
        "crop_video",
        {"input": "input/footage/___nope.mp4", "x": 0, "y": 0, "width": 100, "height": 100},
    )
    assert "not an existing file" in text, _first(text)


def test_crop_refuses_overwrite(call, call_error, clips) -> None:
    args = {
        "input": FIXTURE_A_POSIX, "x": 0, "y": 0, "width": 100, "height": 100,
        "output_name": OUT_CROP_OVERWRITE,
    }
    call("crop_video", args)
    text = call_error("crop_video", args)
    assert "already exists" in text, _first(text)


# ---------------------------------------------------------------------------
# preview_frames
# ---------------------------------------------------------------------------


def test_preview_single(call, clips) -> None:
    payload = call(
        "preview_frames",
        {"input": FIXTURE_A_POSIX, "timestamps": [0.5], "tile_width": 160},
    )
    out_path = project.OUTPUT_DIR / OUT_PREVIEW_DEFAULT
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    dims = video_dims(OUT_PREVIEW_DEFAULT) if is_png else (0, 0)
    assert (
        is_png and dims == (160, 120)
        and payload["output"] == f"output/{OUT_PREVIEW_DEFAULT}"
        and payload["columns"] == 1 and payload["rows"] == 1
        and payload["clamped_to_duration"] is False
    ), f"dims={dims}"


def test_preview_grid(call, clips) -> None:
    payload = call(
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
    assert (
        dims == (320, 240) and payload["columns"] == 2 and payload["rows"] == 2
    ), f"dims={dims} cols={payload['columns']} rows={payload['rows']}"


def test_preview_default_columns(call, clips) -> None:
    payload = call(
        "preview_frames",
        {
            "input": FIXTURE_A_POSIX,
            "timestamps": [0.1, 0.4, 0.7, 1.0, 1.3],
            "tile_width": 160,
            "output_name": OUT_PREVIEW_COLS,
        },
    )
    dims = video_dims(OUT_PREVIEW_COLS)
    assert (
        dims == (640, 240) and payload["columns"] == 4 and payload["rows"] == 2
    ), f"dims={dims} cols={payload['columns']} rows={payload['rows']}"


def test_preview_clamps_to_duration(call, clips) -> None:
    payload = call(
        "preview_frames",
        {
            "input": FIXTURE_A_POSIX,
            "timestamps": [0.5, 99.0],
            "tile_width": 160,
            "output_name": OUT_PREVIEW_CLAMP,
        },
    )
    assert (
        payload["clamped_to_duration"] is True
        and payload["timestamps"][1] <= 2.0
    ), f"timestamps={payload['timestamps']}"


def test_preview_empty_timestamps(call, call_error, clips) -> None:
    text = call_error(
        "preview_frames", {"input": FIXTURE_A_POSIX, "timestamps": []}
    )
    assert "non-empty" in text, _first(text)


def test_preview_negative_timestamp(call, call_error, clips) -> None:
    text = call_error(
        "preview_frames", {"input": FIXTURE_A_POSIX, "timestamps": [-1.0]}
    )
    assert ">= 0" in text, _first(text)


def test_preview_zero_columns(call, call_error, clips) -> None:
    text = call_error(
        "preview_frames",
        {"input": FIXTURE_A_POSIX, "timestamps": [0.5], "columns": 0},
    )
    assert ">= 1" in text, _first(text)


def test_preview_missing_input(call, call_error) -> None:
    text = call_error(
        "preview_frames",
        {"input": "input/footage/___nope.mp4", "timestamps": [0.5]},
    )
    assert "not an existing file" in text, _first(text)
