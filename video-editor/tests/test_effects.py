"""M4 effect-tool tests: fixture generation + in-process tool calls.

Renders two synthetic clips into the isolated project tree (one with audio,
one video only), then drives extract_thumbnail, apply_color, set_volume,
fade, scale_video, apply_blur and apply_sharpen (plus combine_effects smokes
with blur and sharpen) through the in-process MCP server. Blur and sharpen
strength is verified by measuring edge energy (mean luma of an edgedetect
pass) before and after the render. Isolation and fixture generation come from
the shared conftest fixtures (``project_root``, ``media``, ``server``,
``call``, ``call_error``); every output lands in the session's temporary
project tree and is discarded with it.

Run: pytest tests/test_effects.py
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import ffmpeg as runner
from video_editor.media import probe as probe_mod

FIXTURE_A = "___fx_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_C = "___fx_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"

# Outputs produced by the suite (they persist for the session in the isolated
# output dir; OUT_OVERWRITE is created by its own test).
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

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the two fixture clips (A with audio, C video-only)."""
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
        "c": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage",
            name=FIXTURE_C,
        ),
    }


def test_fixture_creation(clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# ---------------------------------------------------------------------------
# extract_thumbnail
# ---------------------------------------------------------------------------


def test_thumb_default(call, clips) -> None:
    payload = call("extract_thumbnail", {"input": FIXTURE_A_POSIX})
    out_path = project.OUTPUT_DIR / OUT_THUMB_DEFAULT
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_THUMB_DEFAULT}"
        and payload["time_seconds"] == 1.0
        and payload["output_size_bytes"] > 0
        and is_png
    ), json.dumps(payload)


def test_thumb_explicit_time(call, clips) -> None:
    payload = call(
        "extract_thumbnail",
        {
            "input": FIXTURE_A_POSIX,
            "time_seconds": 0.5,
            "output_name": OUT_THUMB_EXPLICIT,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_THUMB_EXPLICIT
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    assert (
        payload["output"] == f"output/{OUT_THUMB_EXPLICIT}"
        and payload["time_seconds"] == 0.5
        and payload["output_size_bytes"] > 0
        and is_png
    ), json.dumps(payload)


def test_thumb_clamp_explicit(call, clips) -> None:
    # A time past the end must clamp to the last frame, not hard-fail.
    payload = call(
        "extract_thumbnail",
        {
            "input": FIXTURE_A_POSIX,
            "time_seconds": 99.0,
            "output_name": "___fx_thumb_clamp.png",
        },
    )
    out_path = project.OUTPUT_DIR / "___fx_thumb_clamp.png"
    is_png = out_path.is_file() and out_path.read_bytes()[:8] == PNG_MAGIC
    assert (
        payload["output"] == "output/___fx_thumb_clamp.png"
        and 1.5 <= payload["time_seconds"] <= 2.5
        and payload["output_size_bytes"] > 0
        and is_png
    ), json.dumps(payload)


def test_thumb_negative_time(call_error, clips) -> None:
    text = call_error(
        "extract_thumbnail", {"input": FIXTURE_A_POSIX, "time_seconds": -1.0}
    )
    assert "time_seconds must be >= 0" in text, _first(text)


def test_thumb_missing_input(call_error) -> None:
    text = call_error(
        "extract_thumbnail", {"input": "input/footage/no_such_clip.mp4"}
    )
    assert "not an existing file" in text, _first(text)


# ---------------------------------------------------------------------------
# apply_color
# ---------------------------------------------------------------------------


def test_color_default(call, clips) -> None:
    payload = call("apply_color", {"input": FIXTURE_A_POSIX})
    duration = payload.get("output_duration_seconds")
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_COLOR_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
    ), json.dumps(payload)


def test_color_grayscale(call, clips) -> None:
    payload = call(
        "apply_color",
        {
            "input": FIXTURE_A_POSIX,
            "saturation": 0.0,
            "output_name": OUT_COLOR_GRAY,
        },
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_COLOR_GRAY}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
    ), json.dumps(payload)


def test_color_brightness_out_of_range(call_error, clips) -> None:
    text = call_error(
        "apply_color", {"input": FIXTURE_A_POSIX, "brightness": 2.0}
    )
    assert "brightness must be between" in text, _first(text)


def test_color_saturation_out_of_range(call_error, clips) -> None:
    text = call_error(
        "apply_color", {"input": FIXTURE_A_POSIX, "saturation": 4.0}
    )
    assert "saturation must be between" in text, _first(text)


def test_color_missing_input(call_error) -> None:
    text = call_error(
        "apply_color", {"input": "input/footage/no_such_clip.mp4"}
    )
    assert "not an existing file" in text, _first(text)


# ---------------------------------------------------------------------------
# set_volume
# ---------------------------------------------------------------------------


def test_volume_half(call, clips) -> None:
    payload = call(
        "set_volume", {"input": FIXTURE_A_POSIX, "volume": 0.5}
    )
    summary = probe_out(OUT_VOLUME)
    duration = payload.get("output_duration_seconds")
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_VOLUME}"
        and payload["output_size_bytes"] > 0
        and len(summary["audio"]) == 1  # audio preserved
        and duration is not None
        and 1.8 <= duration <= 2.2
    ), json.dumps(payload)


def test_volume_no_audio_stream(call_error, clips) -> None:
    text = call_error(
        "set_volume", {"input": FIXTURE_C_POSIX, "volume": 0.5}
    )
    assert "has no audio stream" in text, _first(text)


def test_volume_negative(call_error, clips) -> None:
    text = call_error(
        "set_volume", {"input": FIXTURE_A_POSIX, "volume": -1.0}
    )
    assert "volume must be >= 0" in text, _first(text)


def test_volume_missing_input(call_error) -> None:
    text = call_error(
        "set_volume", {"input": "input/footage/no_such_clip.mp4", "volume": 1.0}
    )
    assert "not an existing file" in text, _first(text)


# ---------------------------------------------------------------------------
# fade
# ---------------------------------------------------------------------------


def test_fade_in_and_out(call, clips) -> None:
    payload = call(
        "fade",
        {"input": FIXTURE_A_POSIX, "fade_in": 0.5, "fade_out": 0.5},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_FADE}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
    ), json.dumps(payload)


def test_fade_both_zero(call_error, clips) -> None:
    text = call_error(
        "fade", {"input": FIXTURE_A_POSIX, "fade_in": 0.0, "fade_out": 0.0}
    )
    assert "at least one of fade_in/fade_out" in text, _first(text)


def test_fade_negative(call_error, clips) -> None:
    text = call_error(
        "fade", {"input": FIXTURE_A_POSIX, "fade_in": -1.0, "fade_out": 0.5}
    )
    assert "fade_in must be >= 0" in text, _first(text)


def test_fade_beyond_duration(call_error, clips) -> None:
    text = call_error(
        "fade", {"input": FIXTURE_A_POSIX, "fade_in": 5.0}
    )
    assert "beyond the input duration" in text, _first(text)


def test_fade_missing_input(call_error) -> None:
    text = call_error(
        "fade", {"input": "input/footage/no_such_clip.mp4", "fade_in": 0.5}
    )
    assert "not an existing file" in text, _first(text)


# ---------------------------------------------------------------------------
# scale_video
# ---------------------------------------------------------------------------


def test_scale_width_only(call, clips) -> None:
    payload = call(
        "scale_video", {"input": FIXTURE_A_POSIX, "width": 160}
    )
    summary = probe_out(OUT_SCALE_W)
    video = summary["video"][0]
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_SCALE_W}"
        and payload["output_size_bytes"] > 0
        and video["width"] == 160
        and video["height"] == 120  # aspect preserved, forced even
        and duration is not None
        and 1.8 <= duration <= 2.2
    ), json.dumps(payload)


def test_scale_both_dims(call, clips) -> None:
    payload = call(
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
    assert (
        payload["output"] == f"output/{OUT_SCALE_BOTH}"
        and payload["output_size_bytes"] > 0
        and video["width"] == 160
        and video["height"] == 120
    ), json.dumps(payload)


def test_scale_neither_dim(call_error, clips) -> None:
    text = call_error("scale_video", {"input": FIXTURE_A_POSIX})
    assert "provide at least one of width or height" in text, _first(text)


def test_scale_too_small(call_error, clips) -> None:
    text = call_error(
        "scale_video", {"input": FIXTURE_A_POSIX, "width": 1}
    )
    assert "width must be >= 2" in text, _first(text)


def test_scale_fractional(call_error, clips) -> None:
    text = call_error(
        "scale_video", {"input": FIXTURE_A_POSIX, "width": 100.5}
    )
    assert "whole number" in text, _first(text)


def test_scale_missing_input(call_error) -> None:
    text = call_error(
        "scale_video", {"input": "input/footage/no_such_clip.mp4", "width": 160}
    )
    assert "not an existing file" in text, _first(text)


# M5.4: optional 'fps' parameter on scale_video (additive; the source
# frame rate is preserved when it is not given).


def test_scale_fps_30(call, clips) -> None:
    payload = call(
        "scale_video",
        {
            "input": FIXTURE_A_POSIX,
            "width": 160,
            "fps": 30,
            "output_name": "___fx_scale_fps30.mp4",
        },
    )
    video = probe_out("___fx_scale_fps30.mp4")["video"][0]
    assert (
        abs(video["fps"] - 30.0) <= 0.5
        and payload.get("output_fps") is not None
        and abs(payload["output_fps"] - 30.0) <= 0.5
    ), json.dumps(payload)


def test_scale_fps_60(call, clips) -> None:
    call(
        "scale_video",
        {
            "input": FIXTURE_A_POSIX,
            "width": 160,
            "fps": 60,
            "output_name": "___fx_scale_fps60.mp4",
        },
    )
    video = probe_out("___fx_scale_fps60.mp4")["video"][0]
    assert abs(video["fps"] - 60.0) <= 0.5, json.dumps(video)


def test_scale_no_fps_keeps_source_rate(call, clips) -> None:
    call(
        "scale_video",
        {
            "input": FIXTURE_A_POSIX,
            "height": 120,
            "output_name": "___fx_scale_nofps.mp4",
        },
    )
    video = probe_out("___fx_scale_nofps.mp4")["video"][0]
    assert abs(video["fps"] - 25.0) <= 0.5, json.dumps(video)


def test_scale_fps_zero_rejected(call_error, clips) -> None:
    text = call_error(
        "scale_video", {"input": FIXTURE_A_POSIX, "width": 160, "fps": 0}
    )
    assert "fps must be > 0" in text, _first(text)


def test_scale_fps_negative_rejected(call_error, clips) -> None:
    text = call_error(
        "scale_video", {"input": FIXTURE_A_POSIX, "width": 160, "fps": -5}
    )
    assert "fps must be > 0" in text, _first(text)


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


def test_blur_default(call, clips) -> None:
    payload = call("apply_blur", {"input": FIXTURE_A_POSIX})
    out_path = project.OUTPUT_DIR / OUT_BLUR_DEFAULT
    summary = probe_out(OUT_BLUR_DEFAULT)
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(clips["a"])
    edge_after = _edge_energy(out_path)
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_BLUR_DEFAULT}"
        and payload["sigma"] == 5.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after < edge_before * 0.8  # measured ~0.58 of original
        and bool(summary["audio"])  # audio preserved
    ), json.dumps(
        {
            **payload,
            "edge_before": round(edge_before, 3),
            "edge_after": round(edge_after, 3),
        }
    )


def test_blur_custom_sigma(call, clips) -> None:
    payload = call(
        "apply_blur",
        {
            "input": FIXTURE_A_POSIX,
            "sigma": 10,
            "output_name": OUT_BLUR_S10,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_BLUR_S10
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(clips["a"])
    edge_after = _edge_energy(out_path)
    assert (
        payload["output"] == f"output/{OUT_BLUR_S10}"
        and payload["sigma"] == 10.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after < edge_before * 0.5  # measured ~0.17 of original
    ), json.dumps(
        {
            **payload,
            "edge_before": round(edge_before, 3),
            "edge_after": round(edge_after, 3),
        }
    )


def test_blur_invalid_sigma(call_error, clips) -> None:
    for bad in (0.0, -2.0, 101.0):
        text = call_error(
            "apply_blur", {"input": FIXTURE_A_POSIX, "sigma": bad}
        )
        assert (
            "sigma must be > 0 and <= 100" in text
        ), f"sigma={bad:g}: {_first(text)}"


def test_blur_non_numeric_sigma(call_error, clips) -> None:
    # FastMCP validates the sigma: float parameter with Pydantic before the
    # tool body runs, so a non-numeric value is rejected there ("1 validation
    # error for apply_blurArguments"); apply_blur's own "must be a number"
    # check only guards direct Python calls that skip that validation.
    text = call_error(
        "apply_blur", {"input": FIXTURE_A_POSIX, "sigma": "abc"}
    )
    assert "validation error" in text.lower(), _first(text)


def test_blur_missing_input(call_error) -> None:
    text = call_error(
        "apply_blur", {"input": "input/footage/no_such_clip.mp4"}
    )
    assert "not an existing file" in text, _first(text)


# ---------------------------------------------------------------------------
# combine_effects (blur coverage)
# ---------------------------------------------------------------------------


def test_combine_with_blur(call, clips) -> None:
    payload = call(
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
    assert (
        payload["output"] == f"output/{OUT_COMBINE_BLUR}"
        and payload["effects_applied"] == ["blur", "color", "volume"]
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and out_path.is_file()
    ), json.dumps(payload)


def test_combine_blur_invalid_sigma(call_error, clips) -> None:
    text = call_error(
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "effects": [{"type": "blur", "sigma": 0}]},
    )
    assert "blur.sigma must be > 0" in text, _first(text)


# ---------------------------------------------------------------------------
# apply_sharpen
# ---------------------------------------------------------------------------


def test_sharpen_default(call, clips) -> None:
    payload = call("apply_sharpen", {"input": FIXTURE_A_POSIX})
    out_path = project.OUTPUT_DIR / OUT_SHARPEN_DEFAULT
    summary = probe_out(OUT_SHARPEN_DEFAULT)
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(clips["a"])
    edge_after = _edge_energy(out_path)
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_SHARPEN_DEFAULT}"
        and payload["amount"] == 1.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after > edge_before * 1.05  # measured ~1.32 of original
        and bool(summary["audio"])  # audio preserved
    ), json.dumps(
        {
            **payload,
            "edge_before": round(edge_before, 3),
            "edge_after": round(edge_after, 3),
        }
    )


def test_sharpen_custom_amount(call, clips) -> None:
    payload = call(
        "apply_sharpen",
        {
            "input": FIXTURE_A_POSIX,
            "amount": 2.0,
            "output_name": OUT_SHARPEN_STRONG,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_SHARPEN_STRONG
    duration = payload.get("output_duration_seconds")
    edge_before = _edge_energy(clips["a"])
    edge_after = _edge_energy(out_path)
    assert (
        payload["output"] == f"output/{OUT_SHARPEN_STRONG}"
        and payload["amount"] == 2.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and edge_after > edge_before * 1.1  # measured ~1.77 of original
    ), json.dumps(
        {
            **payload,
            "edge_before": round(edge_before, 3),
            "edge_after": round(edge_after, 3),
        }
    )


def test_sharpen_invalid_amount(call_error, clips) -> None:
    for bad in (0.0, -2.0, 5.5):
        text = call_error(
            "apply_sharpen", {"input": FIXTURE_A_POSIX, "amount": bad}
        )
        assert (
            "amount must be > 0 and <= 5" in text
        ), f"amount={bad:g}: {_first(text)}"


def test_sharpen_non_numeric_amount(call_error, clips) -> None:
    # FastMCP validates the amount: float parameter with Pydantic before the
    # tool body runs, so a non-numeric value is rejected there ("1 validation
    # error for apply_sharpenArguments"); apply_sharpen's own "must be a
    # number" check only guards direct Python calls that skip that validation.
    text = call_error(
        "apply_sharpen", {"input": FIXTURE_A_POSIX, "amount": "abc"}
    )
    assert "validation error" in text.lower(), _first(text)


def test_sharpen_missing_input(call_error) -> None:
    text = call_error(
        "apply_sharpen", {"input": "input/footage/no_such_clip.mp4"}
    )
    assert "not an existing file" in text, _first(text)


# ---------------------------------------------------------------------------
# combine_effects (sharpen coverage)
# ---------------------------------------------------------------------------


def test_combine_with_sharpen(call, clips) -> None:
    payload = call(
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
    assert (
        payload["output"] == f"output/{OUT_COMBINE_SHARPEN}"
        and payload["effects_applied"] == ["sharpen", "color", "volume"]
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and out_path.is_file()
    ), json.dumps(payload)


def test_combine_sharpen_invalid_amount(call_error, clips) -> None:
    text = call_error(
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "effects": [{"type": "sharpen", "amount": 0}]},
    )
    assert "sharpen.amount must be > 0" in text, _first(text)


# ---------------------------------------------------------------------------
# cross-cutting guards
# ---------------------------------------------------------------------------


def test_refuses_overwrite(call, call_error, clips) -> None:
    call(
        "apply_color",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_OVERWRITE},
    )
    text = call_error(
        "apply_color",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_OVERWRITE},
    )
    assert "already exists" in text, _first(text)


def test_output_name_traversal(call_error, clips) -> None:
    text = call_error(
        "apply_color",
        {"input": FIXTURE_A_POSIX, "output_name": "sub/color.mp4"},
    )
    assert "bare filename" in text, _first(text)
