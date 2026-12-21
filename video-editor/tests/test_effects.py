"""M4 effect-tool tests: fixture generation + in-process tool calls.

Creates two synthetic clips under input/footage/ (one with audio, one video
only), then drives extract_thumbnail, apply_color, set_volume, fade,
only), then drives extract_thumbnail, apply_color, set_volume, fade,
scale_video, apply_blur and apply_sharpen (plus combine_effects smokes with
blur and sharpen) through ``create_server()`` + ``MCPServer.call_tool`` (no
transport needed). Every
fixture and every output produced by the run is removed on exit so the
project tree stays clean.

Run: venv\\Scripts\\python.exe tests\\test_effects.py
"""

from __future__ import annotations

import asyncio
import json
import os
import re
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
FIXTURE_C = "___fx_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_PATHS = {
    "a": project.FOOTAGE_DIR / FIXTURE_A,
    "c": project.FOOTAGE_DIR / FIXTURE_C,
}
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"

# Outputs produced by the run; removed on exit.
OUT_THUMB_DEFAULT = "___fx_a_thumb.png"
OUT_THUMB_EXPLICIT = "___fx_thumb_explicit.png"
OUT_COLOR_DEFAULT = "___fx_a_color.mp4"
OUT_COLOR_GRAY = "___fx_color_gray.mp4"
OUT_VOLUME = "___fx_a_volume.mp4"
OUT_FADE = "___fx_a_fade.mp4"
OUT_SCALE_W = "___fx_a_scaled.mp4"
OUT_SCALE_BOTH = "___fx_scale_both.mp4"
OUT_BLUR_DEFAULT = "___fx_a_blurred.mp4"
OUT_BLUR_S10 = "___fx_a_blur_s10.mp4"
OUT_COMBINE_BLUR = "___fx_a_blur_combined.mp4"
OUT_SHARPEN_DEFAULT = "___fx_a_sharpened.mp4"
OUT_SHARPEN_STRONG = "___fx_a_sharpened_strong.mp4"
OUT_COMBINE_SHARPEN = "___fx_a_sharpen_combined.mp4"
OUT_OVERWRITE = "___fx_overwrite.mp4"
PRODUCED_OUTPUTS = [
    OUT_THUMB_DEFAULT,
    OUT_THUMB_EXPLICIT,
    OUT_COLOR_DEFAULT,
    OUT_COLOR_GRAY,
    OUT_VOLUME,
    OUT_FADE,
    OUT_SCALE_W,
    OUT_SCALE_BOTH,
    OUT_BLUR_DEFAULT,
    OUT_BLUR_S10,
    OUT_COMBINE_BLUR,
    OUT_SHARPEN_DEFAULT,
    OUT_SHARPEN_STRONG,
    OUT_COMBINE_SHARPEN,
    OUT_OVERWRITE,
]

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def create_fixtures() -> None:
    """Generate the two fixture clips (A with audio, C video-only)."""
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
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-an",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(FIXTURE_PATHS["c"]),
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


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def test_fixture_creation() -> None:
    try:
        create_fixtures()
    except runner.FFmpegError as exc:
        record("fixtures_created", False, f"{exc} {exc.stderr_tail or ''}")
        return
    sizes = {key: path.stat().st_size for key, path in FIXTURE_PATHS.items()}
    record(
        "fixtures_created",
        all(size > 0 for size in sizes.values()),
        json.dumps(sizes),
    )


# ---------------------------------------------------------------------------
# extract_thumbnail
# ---------------------------------------------------------------------------


def test_thumb_default(server) -> None:
    payload = call(server, "extract_thumbnail", {"input": FIXTURE_A_POSIX})
    out_path = project.OUTPUT_DIR / OUT_THUMB_DEFAULT
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    ok = (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_THUMB_DEFAULT}"
        and payload["time_seconds"] == 1.0
        and payload["output_size_bytes"] > 0
        and is_png
    )
    record("thumb_default", ok, json.dumps(payload))


def test_thumb_explicit_time(server) -> None:
    payload = call(
        server,
        "extract_thumbnail",
        {
            "input": FIXTURE_A_POSIX,
            "time_seconds": 0.5,
            "output_name": OUT_THUMB_EXPLICIT,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_THUMB_EXPLICIT
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    ok = (
        payload["output"] == f"output/{OUT_THUMB_EXPLICIT}"
        and payload["time_seconds"] == 0.5
        and payload["output_size_bytes"] > 0
        and is_png
    )
    record("thumb_explicit_time", ok, json.dumps(payload))


def test_thumb_clamp_explicit(server) -> None:
    # A time past the end must clamp to the last frame, not hard-fail.
    payload = call(
        server,
        "extract_thumbnail",
        {
            "input": FIXTURE_A_POSIX,
            "time_seconds": 99.0,
            "output_name": "___fx_thumb_clamp.png",
        },
    )
    out_path = project.OUTPUT_DIR / "___fx_thumb_clamp.png"
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    PRODUCED_OUTPUTS.append("___fx_thumb_clamp.png")
    ok = (
        payload["output"] == "output/___fx_thumb_clamp.png"
        and 1.5 <= payload["time_seconds"] <= 2.5
        and payload["output_size_bytes"] > 0
        and is_png
    )
    record("thumb_clamp_explicit", ok, json.dumps(payload))


def test_thumb_negative_time(server) -> None:
    text = call_expect_error(
        server, "extract_thumbnail", {"input": FIXTURE_A_POSIX, "time_seconds": -1.0}
    )
    record("thumb_negative_time", "time_seconds must be >= 0" in text, _first(text))


def test_thumb_missing_input(server) -> None:
    text = call_expect_error(
        server, "extract_thumbnail", {"input": "input/footage/no_such_clip.mp4"}
    )
    record("thumb_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------
# apply_color
# ---------------------------------------------------------------------------


def test_color_default(server) -> None:
    payload = call(server, "apply_color", {"input": FIXTURE_A_POSIX})
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_COLOR_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
    )
    record("color_default", ok, json.dumps(payload))


def test_color_grayscale(server) -> None:
    payload = call(
        server,
        "apply_color",
        {
            "input": FIXTURE_A_POSIX,
            "saturation": 0.0,
            "output_name": OUT_COLOR_GRAY,
        },
    )
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["output"] == f"output/{OUT_COLOR_GRAY}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
    )
    record("color_grayscale", ok, json.dumps(payload))


def test_color_brightness_out_of_range(server) -> None:
    text = call_expect_error(
        server, "apply_color", {"input": FIXTURE_A_POSIX, "brightness": 2.0}
    )
    record(
        "color_brightness_out_of_range",
        "brightness must be between" in text,
        _first(text),
    )


def test_color_saturation_out_of_range(server) -> None:
    text = call_expect_error(
        server, "apply_color", {"input": FIXTURE_A_POSIX, "saturation": 4.0}
    )
    record(
        "color_saturation_out_of_range",
        "saturation must be between" in text,
        _first(text),
    )


def test_color_missing_input(server) -> None:
    text = call_expect_error(
        server, "apply_color", {"input": "input/footage/no_such_clip.mp4"}
    )
    record("color_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------
# set_volume
# ---------------------------------------------------------------------------


def test_volume_half(server) -> None:
    payload = call(
        server, "set_volume", {"input": FIXTURE_A_POSIX, "volume": 0.5}
    )
    summary = probe_out(OUT_VOLUME)
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_VOLUME}"
        and payload["output_size_bytes"] > 0
        and len(summary["audio"]) == 1  # audio preserved
        and duration is not None
        and 1.8 <= duration <= 2.2
    )
    record("volume_half", ok, json.dumps(payload))


def test_volume_no_audio_stream(server) -> None:
    text = call_expect_error(
        server, "set_volume", {"input": FIXTURE_C_POSIX, "volume": 0.5}
    )
    record("volume_no_audio_stream", "has no audio stream" in text, _first(text))


def test_volume_negative(server) -> None:
    text = call_expect_error(
        server, "set_volume", {"input": FIXTURE_A_POSIX, "volume": -1.0}
    )
    record("volume_negative", "volume must be >= 0" in text, _first(text))


def test_volume_missing_input(server) -> None:
    text = call_expect_error(
        server, "set_volume", {"input": "input/footage/no_such_clip.mp4", "volume": 1.0}
    )
    record("volume_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------
# fade
# ---------------------------------------------------------------------------


def test_fade_in_and_out(server) -> None:
    payload = call(
        server,
        "fade",
        {"input": FIXTURE_A_POSIX, "fade_in": 0.5, "fade_out": 0.5},
    )
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_FADE}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
    )
    record("fade_in_and_out", ok, json.dumps(payload))


def test_fade_both_zero(server) -> None:
    text = call_expect_error(
        server, "fade", {"input": FIXTURE_A_POSIX, "fade_in": 0.0, "fade_out": 0.0}
    )
    record(
        "fade_both_zero",
        "at least one of fade_in/fade_out" in text,
        _first(text),
    )


def test_fade_negative(server) -> None:
    text = call_expect_error(
        server, "fade", {"input": FIXTURE_A_POSIX, "fade_in": -1.0, "fade_out": 0.5}
    )
    record("fade_negative", "fade_in must be >= 0" in text, _first(text))


def test_fade_beyond_duration(server) -> None:
    text = call_expect_error(
        server, "fade", {"input": FIXTURE_A_POSIX, "fade_in": 5.0}
    )
    record(
        "fade_beyond_duration",
        "beyond the input duration" in text,
        _first(text),
    )


def test_fade_missing_input(server) -> None:
    text = call_expect_error(
        server, "fade", {"input": "input/footage/no_such_clip.mp4", "fade_in": 0.5}
    )
    record("fade_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------
# scale_video
# ---------------------------------------------------------------------------


def test_scale_width_only(server) -> None:
    payload = call(
        server, "scale_video", {"input": FIXTURE_A_POSIX, "width": 160}
    )
    summary = probe_out(OUT_SCALE_W)
    video = summary["video"][0]
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["output"] == f"output/{OUT_SCALE_W}"
        and payload["output_size_bytes"] > 0
        and video["width"] == 160
        and video["height"] == 120  # aspect preserved, forced even
        and duration is not None
        and 1.8 <= duration <= 2.2
    )
    record("scale_width_only", ok, json.dumps(payload))


def test_scale_both_dims(server) -> None:
    payload = call(
        server,
        "scale_video",
        {
            "input": FIXTURE_A_POSIX,
            "width": 160,
            "height": 120,
            "output_name": OUT_SCALE_BOTH,
        },
    )
    summary = probe_out(OUT_SCALE_BOTH)
    video = summary["video"][0]
    ok = (
        payload["output"] == f"output/{OUT_SCALE_BOTH}"
        and payload["output_size_bytes"] > 0
        and video["width"] == 160
        and video["height"] == 120
    )
    record("scale_both_dims", ok, json.dumps(payload))


def test_scale_neither_dim(server) -> None:
    text = call_expect_error(server, "scale_video", {"input": FIXTURE_A_POSIX})
    record(
        "scale_neither_dim",
        "provide at least one of width or height" in text,
        _first(text),
    )


def test_scale_too_small(server) -> None:
    text = call_expect_error(
        server, "scale_video", {"input": FIXTURE_A_POSIX, "width": 1}
    )
    record("scale_too_small", "width must be >= 2" in text, _first(text))


def test_scale_fractional(server) -> None:
    text = call_expect_error(
        server, "scale_video", {"input": FIXTURE_A_POSIX, "width": 100.5}
    )
    record("scale_fractional", "whole number" in text, _first(text))


def test_scale_missing_input(server) -> None:
    text = call_expect_error(
        server, "scale_video", {"input": "input/footage/no_such_clip.mp4", "width": 160}
    )
    record("scale_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------
# apply_blur
# ---------------------------------------------------------------------------


def _edge_energy(video_path: Path) -> float:
    """Edge energy of *video_path*: mean luma (YAVG) of its edgedetect output.

    Blur strength is verified by measuring how much the blur reduces edge
    energy: testsrc is full of sharp edges, so a real Gaussian blur must
    lower the edge map's brightness (measured on this fixture: sigma=5 keeps
    ~58%, sigma=10 ~17%). Sharpening uses the same measurement in the other
    direction (amount=1.0 raises edge energy to ~132% of the original,
    amount=2.0 to ~177%). The metadata filter writes to a RELATIVE file —
    absolute Windows paths carry a drive colon that av_dict_parse_string
    splits on — and is unlinked here. (No ``key=`` selector: this ffmpeg
    build writes an empty file when the key filter is set, so the full dump
    is parsed with a regex instead.)
    """
    meta_name = f".tmp_edge_{os.getpid()}.txt"
    try:
        runner.run_ffmpeg(
            [
                "-hide_banner", "-loglevel", "error",
                "-i", str(video_path),
                "-vf",
                "edgedetect=low=0.1:high=0.3,signalstats,"
                "metadata=print:file=" + meta_name,
                "-f", "null", "-",
            ],
            timeout=120,
        )
        text = Path(meta_name).read_text(encoding="utf-8")
    finally:
        Path(meta_name).unlink(missing_ok=True)
    values = [
        float(value)
        for value in re.findall(r"lavfi\.signalstats\.YAVG=([0-9.]+)", text)
    ]
    if not values:
        raise AssertionError(f"no YAVG samples captured for {video_path}")
    head = values[:5]
    return sum(head) / len(head)


def test_blur_default(server) -> None:
    payload = call(server, "apply_blur", {"input": FIXTURE_A_POSIX})
    out_path = project.OUTPUT_DIR / OUT_BLUR_DEFAULT
    summary = probe_out(OUT_BLUR_DEFAULT)
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(FIXTURE_PATHS["a"])
    edge_after = _edge_energy(out_path)
    ok = (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_BLUR_DEFAULT}"
        and payload["sigma"] == 5.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after < edge_before * 0.8  # measured ~0.58 of original
        and bool(summary["audio"])  # audio preserved
    )
    record(
        "blur_default",
        ok,
        json.dumps(
            {
                **payload,
                "edge_before": round(edge_before, 3),
                "edge_after": round(edge_after, 3),
            }
        ),
    )


def test_blur_custom_sigma(server) -> None:
    payload = call(
        server,
        "apply_blur",
        {
            "input": FIXTURE_A_POSIX,
            "sigma": 10,
            "output_name": OUT_BLUR_S10,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_BLUR_S10
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(FIXTURE_PATHS["a"])
    edge_after = _edge_energy(out_path)
    ok = (
        payload["output"] == f"output/{OUT_BLUR_S10}"
        and payload["sigma"] == 10.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after < edge_before * 0.5  # measured ~0.17 of original
    )
    record(
        "blur_custom_sigma",
        ok,
        json.dumps(
            {
                **payload,
                "edge_before": round(edge_before, 3),
                "edge_after": round(edge_after, 3),
            }
        ),
    )


def test_blur_invalid_sigma(server) -> None:
    for bad in (0.0, -2.0, 101.0):
        text = call_expect_error(
            server, "apply_blur", {"input": FIXTURE_A_POSIX, "sigma": bad}
        )
        record(
            f"blur_invalid_sigma_{bad:g}",
            "sigma must be > 0 and <= 100" in text,
            _first(text),
        )


def test_blur_non_numeric_sigma(server) -> None:
    # FastMCP validates the sigma: float parameter with Pydantic before the
    # tool body runs, so a non-numeric value is rejected there ("1 validation
    # error for apply_blurArguments"); apply_blur's own "must be a number"
    # check only guards direct Python calls that skip that validation.
    text = call_expect_error(
        server, "apply_blur", {"input": FIXTURE_A_POSIX, "sigma": "abc"}
    )
    record(
        "blur_non_numeric_sigma",
        "validation error" in text.lower(),
        _first(text),
    )


def test_blur_missing_input(server) -> None:
    text = call_expect_error(
        server, "apply_blur", {"input": "input/footage/no_such_clip.mp4"}
    )
    record("blur_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------
# combine_effects (blur coverage)
# ---------------------------------------------------------------------------


def test_combine_with_blur(server) -> None:
    payload = call(
        server,
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "blur", "sigma": 8},
                {"type": "color", "brightness": 0.1},
                {"type": "volume", "volume": 0.5},
            ],
            "output_name": OUT_COMBINE_BLUR,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_COMBINE_BLUR
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["output"] == f"output/{OUT_COMBINE_BLUR}"
        and payload["effects_applied"] == ["blur", "color", "volume"]
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and out_path.is_file()
    )
    record("combine_with_blur", ok, json.dumps(payload))


def test_combine_blur_invalid_sigma(server) -> None:
    text = call_expect_error(
        server,
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "effects": [{"type": "blur", "sigma": 0}]},
    )
    record(
        "combine_blur_invalid_sigma",
        "blur.sigma must be > 0" in text,
        _first(text),
    )


# ---------------------------------------------------------------------------
# apply_sharpen
# ---------------------------------------------------------------------------


def test_sharpen_default(server) -> None:
    payload = call(server, "apply_sharpen", {"input": FIXTURE_A_POSIX})
    out_path = project.OUTPUT_DIR / OUT_SHARPEN_DEFAULT
    summary = probe_out(OUT_SHARPEN_DEFAULT)
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(FIXTURE_PATHS["a"])
    edge_after = _edge_energy(out_path)
    ok = (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_SHARPEN_DEFAULT}"
        and payload["amount"] == 1.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after > edge_before * 1.05  # measured ~1.32 of original
        and bool(summary["audio"])  # audio preserved
    )
    record(
        "sharpen_default",
        ok,
        json.dumps(
            {
                **payload,
                "edge_before": round(edge_before, 3),
                "edge_after": round(edge_after, 3),
            }
        ),
    )


def test_sharpen_custom_amount(server) -> None:
    payload = call(
        server,
        "apply_sharpen",
        {
            "input": FIXTURE_A_POSIX,
            "amount": 2.0,
            "output_name": OUT_SHARPEN_STRONG,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_SHARPEN_STRONG
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(FIXTURE_PATHS["a"])
    edge_after = _edge_energy(out_path)
    ok = (
        payload["output"] == f"output/{OUT_SHARPEN_STRONG}"
        and payload["amount"] == 2.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after > edge_before * 1.1  # measured ~1.77 of original
    )
    record(
        "sharpen_custom_amount",
        ok,
        json.dumps(
            {
                **payload,
                "edge_before": round(edge_before, 3),
                "edge_after": round(edge_after, 3),
            }
        ),
    )


def test_sharpen_invalid_amount(server) -> None:
    for bad in (0.0, -2.0, 5.5):
        text = call_expect_error(
            server, "apply_sharpen", {"input": FIXTURE_A_POSIX, "amount": bad}
        )
        record(
            f"sharpen_invalid_amount_{bad:g}",
            "amount must be > 0 and <= 5" in text,
            _first(text),
        )


def test_sharpen_non_numeric_amount(server) -> None:
    # FastMCP validates the amount: float parameter with Pydantic before the
    # tool body runs, so a non-numeric value is rejected there ("1 validation
    # error for apply_sharpenArguments"); apply_sharpen's own "must be a
    # number" check only guards direct Python calls that skip that validation.
    text = call_expect_error(
        server, "apply_sharpen", {"input": FIXTURE_A_POSIX, "amount": "abc"}
    )
    record(
        "sharpen_non_numeric_amount",
        "validation error" in text.lower(),
        _first(text),
    )


def test_sharpen_missing_input(server) -> None:
    text = call_expect_error(
        server, "apply_sharpen", {"input": "input/footage/no_such_clip.mp4"}
    )
    record("sharpen_missing_input", "not an existing file" in text, _first(text))


# ---------------------------------------------------------------------------
# combine_effects (sharpen coverage)
# ---------------------------------------------------------------------------


def test_combine_with_sharpen(server) -> None:
    payload = call(
        server,
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "sharpen", "amount": 1.5},
                {"type": "color", "brightness": 0.1},
                {"type": "volume", "volume": 0.5},
            ],
            "output_name": OUT_COMBINE_SHARPEN,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_COMBINE_SHARPEN
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["output"] == f"output/{OUT_COMBINE_SHARPEN}"
        and payload["effects_applied"] == ["sharpen", "color", "volume"]
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and out_path.is_file()
    )
    record("combine_with_sharpen", ok, json.dumps(payload))


def test_combine_sharpen_invalid_amount(server) -> None:
    text = call_expect_error(
        server,
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "effects": [{"type": "sharpen", "amount": 0}]},
    )
    record(
        "combine_sharpen_invalid_amount",
        "sharpen.amount must be > 0" in text,
        _first(text),
    )


# ---------------------------------------------------------------------------
# cross-cutting guards
# ---------------------------------------------------------------------------


def test_refuses_overwrite(server) -> None:
    call(
        server,
        "apply_color",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_OVERWRITE},
    )
    text = call_expect_error(
        server,
        "apply_color",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_OVERWRITE},
    )
    record("refuses_overwrite", "already exists" in text, _first(text))


def test_output_name_traversal(server) -> None:
    text = call_expect_error(
        server,
        "apply_color",
        {"input": FIXTURE_A_POSIX, "output_name": "sub/color.mp4"},
    )
    record(
        "output_name_traversal",
        "bare filename" in text,
        _first(text),
    )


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
        test_thumb_default(server)
        test_thumb_explicit_time(server)
        test_thumb_clamp_explicit(server)
        test_thumb_negative_time(server)
        test_thumb_missing_input(server)
        test_color_default(server)
        test_color_grayscale(server)
        test_color_brightness_out_of_range(server)
        test_color_saturation_out_of_range(server)
        test_color_missing_input(server)
        test_volume_half(server)
        test_volume_no_audio_stream(server)
        test_volume_negative(server)
        test_volume_missing_input(server)
        test_fade_in_and_out(server)
        test_fade_both_zero(server)
        test_fade_negative(server)
        test_fade_beyond_duration(server)
        test_fade_missing_input(server)
        test_scale_width_only(server)
        test_scale_both_dims(server)
        test_scale_neither_dim(server)
        test_scale_too_small(server)
        test_scale_fractional(server)
        test_scale_missing_input(server)
        test_blur_default(server)
        test_blur_custom_sigma(server)
        test_blur_invalid_sigma(server)
        test_blur_non_numeric_sigma(server)
        test_blur_missing_input(server)
        test_combine_with_blur(server)
        test_combine_blur_invalid_sigma(server)
        test_sharpen_default(server)
        test_sharpen_custom_amount(server)
        test_sharpen_invalid_amount(server)
        test_sharpen_non_numeric_amount(server)
        test_sharpen_missing_input(server)
        test_combine_with_sharpen(server)
        test_combine_sharpen_invalid_amount(server)
        test_refuses_overwrite(server)
        test_output_name_traversal(server)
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
