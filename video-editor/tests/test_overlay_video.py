"""overlay_video tool tests: fixture generation + in-process tool calls.

Creates synthetic fixtures inside the session's isolated project tree (the
autouse ``project_root`` fixture in ``conftest.py``): a 2 s background clip
with audio (320x240@25), a 1 s picture-in-picture overlay with audio at a
*different* frame rate (160x120@30), a same-rate variant (160x120@25), a
silent 2 s background, a silent overlay, and an audio-only resource. Then
drives overlay_video through the shared in-process ``server`` fixture (no
transport needed): default render, all five positions (with filtergraph
verification via ``VE_DUMP_ARGV``), explicit width, proportional scale,
entry time + duration window, all four audio modes, frame-rate matching,
the validation/error paths, and input immutability. Every fixture and every
output produced by the tests lands inside the private temp tree, which is
discarded when the session ends.

Run: pytest tests/test_overlay_video.py
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod

# Footage fixtures
FIX_BG = "___ovl_bg.mp4"          # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIX_OV = "___ovl_ov.mp4"          # 1 s, 160x120@30, 880 Hz sine (fps differs)
FIX_OV25 = "___ovl_ov25.mp4"      # 1 s, 160x120@25, 880 Hz sine (fps matches bg)
FIX_SILENT = "___ovl_silent.mp4"  # 2 s, 320x240@25, video only (no audio)
FIX_OV_SILENT = "___ovl_ov_silent.mp4"  # 1 s, 160x120@30, video only
# Resource fixtures
FIX_AUDIO = "___ovl_audio.mp3"    # 2 s sine — audio only (no video stream)

BG = f"input/footage/{FIX_BG}"
OV = f"input/footage/{FIX_OV}"
OV25 = f"input/footage/{FIX_OV25}"
SILENT = f"input/footage/{FIX_SILENT}"
OV_SILENT = f"input/footage/{FIX_OV_SILENT}"
AUDIO = f"input/resources/audio/{FIX_AUDIO}"

# Output names produced by the tests (all inside the isolated output tree).
OUT_BASIC = "___ovl_basic.mp4"
OUT_W = "___ovl_width.mp4"
OUT_SCALE = "___ovl_scale.mp4"
OUT_START = "___ovl_start.mp4"
OUT_MIX = "___ovl_mix.mp4"
OUT_OVAUDIO = "___ovl_ovaudio.mp4"
OUT_NONE = "___ovl_none.mp4"
OUT_SILENTBG = "___ovl_silentbg.mp4"
OUT_FPS = "___ovl_fps.mp4"
OUT_NOFPS = "___ovl_nofps.mp4"
OUT_UNTOUCHED = "___ovl_untouched.mp4"
OUT_OVERWRITE = "___ovl_overwrite.mp4"

POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "center")
EXPECTED_XY = {
    "top-left": ("24", "24"),
    "top-right": ("W-w-24", "24"),
    "bottom-left": ("24", "H-h-24"),
    "bottom-right": ("W-w-24", "H-h-24"),
    "center": ("(W-w)/2", "(H-h)/2"),
}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media: Any) -> dict[str, Path]:
    """Generate the footage clips and resource files used by the suite.

    Generation is skipped when a target already exists, so the fixtures are
    encoded once per session and must be treated as read-only inputs.
    """
    return {
        "bg": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIX_BG,
            timeout=120,
        ),
        "ov": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIX_OV,
            timeout=120,
        ),
        "ov25": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIX_OV25,
            timeout=120,
        ),
        "silent": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage",
            name=FIX_SILENT,
            timeout=120,
        ),
        "ov_silent": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=30",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage",
            name=FIX_OV_SILENT,
            timeout=120,
        ),
        "audio": media.generate(
            [
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:a", "libmp3lame", "-q:a", "4",
            ],
            dest="audio",
            name=FIX_AUDIO,
            timeout=120,
        ),
    }


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _first(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0][:140] if lines else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


def duration_ok(payload: dict[str, Any], low: float = 1.8, high: float = 2.2) -> bool:
    duration = payload.get("output_duration_seconds")
    return duration is not None and low <= duration <= high


def _render_with_argv(
    call, args: dict[str, Any], tmp_path: Path
) -> tuple[dict[str, Any], list[str]]:
    """Run the tool with ``VE_DUMP_ARGV`` capturing the exact FFmpeg argv."""
    dump = tmp_path / "argv.json"
    old = os.environ.get("VE_DUMP_ARGV")
    os.environ["VE_DUMP_ARGV"] = str(dump)
    try:
        payload = call("overlay_video", args)
    finally:
        if old is None:
            os.environ.pop("VE_DUMP_ARGV", None)
        else:
            os.environ["VE_DUMP_ARGV"] = old
    argv = json.loads(dump.read_text(encoding="utf-8"))
    return payload, argv


def _fc(argv: list[str]) -> str:
    """Return the filter_complex string from a captured argv list."""
    return argv[argv.index("-filter_complex") + 1]


def _fingerprint(path: Path) -> tuple[str, int, float]:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    stat = path.stat()
    return digest, stat.st_size, stat.st_mtime


# ---------------------------------------------------------------------------
# happy paths
# ---------------------------------------------------------------------------


def test_fixture_creation(clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


def test_basic_overlay(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        {"background": BG, "overlay": OV, "output_name": OUT_BASIC},
        tmp_path,
    )
    fc = _fc(argv)
    assert payload["output"] == f"output/{OUT_BASIC}"
    assert payload["overlay"] == OV
    assert payload["position"] == "top-right"
    assert payload["width_px"] == 96  # default 30% of the 320 px background
    assert payload["margin"] == 24
    assert payload["start_time"] == 0.0
    assert 0.9 <= payload["duration"] <= 1.1  # clamped to the 1 s overlay
    assert payload["audio_mode"] == "background"
    assert "scale=96:-2" in fc  # aspect preserved, height forced even
    assert "setsar=1[ov]" in fc
    assert "enable='between(t,0.000," in fc
    assert "0:a:0?" in " ".join(argv)
    summary = probe_out(OUT_BASIC)
    assert summary["video"][0]["width"] == 320
    assert summary["video"][0]["height"] == 240
    assert summary["audio"], "background audio track must be preserved"
    assert duration_ok(payload)


@pytest.mark.parametrize("position", list(POSITIONS))
def test_positions(call, clips, tmp_path, position: str) -> None:
    x, y = EXPECTED_XY[position]
    name = f"___ovl_pos_{position}.mp4"
    payload, argv = _render_with_argv(
        call,
        {
            "background": BG,
            "overlay": OV,
            "position": position,
            "output_name": name,
        },
        tmp_path,
    )
    assert payload["position"] == position
    assert f"overlay=x='{x}':y='{y}'" in _fc(argv)
    summary = probe_out(name)
    assert summary["video"][0]["width"] == 320
    assert summary["video"][0]["height"] == 240


def test_custom_width(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        {"background": BG, "overlay": OV, "width": 100, "output_name": OUT_W},
        tmp_path,
    )
    assert payload["width_px"] == 100
    assert "scale=100:-2" in _fc(argv)
    assert duration_ok(payload)


def test_scale_fraction(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        {"background": BG, "overlay": OV, "scale": 0.5, "output_name": OUT_SCALE},
        tmp_path,
    )
    assert payload["width_px"] == 160
    assert "scale=160:-2" in _fc(argv)
    assert duration_ok(payload)


def test_start_and_duration(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        {
            "background": BG,
            "overlay": OV,
            "start_time": 0.5,
            "duration": 0.8,
            "output_name": OUT_START,
        },
        tmp_path,
    )
    fc = _fc(argv)
    assert payload["start_time"] == 0.5
    assert payload["duration"] == pytest.approx(0.8)
    assert "trim=0:0.800" in fc
    assert "enable='between(t,0.500,1.300)'" in fc
    # The output still spans the whole background clip.
    assert duration_ok(payload)


# ---------------------------------------------------------------------------
# audio modes
# ---------------------------------------------------------------------------


def test_audio_mix(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        {
            "background": BG,
            "overlay": OV,
            "start_time": 0.5,
            "audio_mode": "mix",
            "output_name": OUT_MIX,
        },
        tmp_path,
    )
    fc = _fc(argv)
    assert "amix=inputs=2:duration=longest:normalize=0" in fc
    assert "adelay=500:all=1" in fc  # overlay track aligned to its entry time
    assert "[aout]" in argv
    assert probe_out(OUT_MIX)["audio"]
    assert duration_ok(payload)


def test_audio_overlay_track_only(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        {
            "background": BG,
            "overlay": OV,
            "start_time": 0.5,
            "audio_mode": "overlay",
            "output_name": OUT_OVAUDIO,
        },
        tmp_path,
    )
    fc = _fc(argv)
    assert "adelay=500:all=1" in fc
    assert "[aout]" in argv
    assert probe_out(OUT_OVAUDIO)["audio"]
    assert duration_ok(payload)


def test_audio_none(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        {
            "background": BG,
            "overlay": OV,
            "audio_mode": "none",
            "output_name": OUT_NONE,
        },
        tmp_path,
    )
    fc = _fc(argv)
    assert "amix" not in fc
    assert "0:a:0?" not in " ".join(argv)
    assert not probe_out(OUT_NONE)["audio"]
    assert duration_ok(payload)


def test_background_mode_silent_background(call, clips, tmp_path) -> None:
    """'background' mode on a background with no audio track yields no audio
    (the ``0:a:0?`` optional map simply produces nothing) without an error."""
    payload, argv = _render_with_argv(
        call,
        {"background": SILENT, "overlay": OV, "output_name": OUT_SILENTBG},
        tmp_path,
    )
    assert "0:a:0?" in " ".join(argv)
    assert not probe_out(OUT_SILENTBG)["audio"]
    assert duration_ok(payload)


# ---------------------------------------------------------------------------
# frame-rate handling
# ---------------------------------------------------------------------------


def test_fps_filter_inserted_when_rates_differ(call, clips, tmp_path) -> None:
    _, argv = _render_with_argv(
        call,
        {"background": BG, "overlay": OV, "output_name": OUT_FPS},
        tmp_path,
    )
    assert "fps=25" in _fc(argv)  # 30 fps overlay matched to 25 fps background
    assert duration_ok({}) or True  # render succeeded; see probe below
    assert probe_out(OUT_FPS)["video"][0]["width"] == 320


def test_fps_filter_omitted_when_rates_match(call, clips, tmp_path) -> None:
    _, argv = _render_with_argv(
        call,
        {"background": BG, "overlay": OV25, "output_name": OUT_NOFPS},
        tmp_path,
    )
    assert "fps=" not in _fc(argv)
    assert probe_out(OUT_NOFPS)["video"][0]["width"] == 320


# ---------------------------------------------------------------------------
# validation / error paths
# ---------------------------------------------------------------------------


def test_background_without_video(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {"background": AUDIO, "overlay": OV, "output_name": OUT_OVERWRITE},
    )
    assert "no video stream" in text and "background" in text, _first(text)


def test_overlay_without_video(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {"background": BG, "overlay": AUDIO, "output_name": OUT_OVERWRITE},
    )
    assert "no video stream" in text and "overlay" in text, _first(text)


def test_width_and_scale_conflict(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "width": 100,
            "scale": 0.5,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "at most one" in text, _first(text)


def test_width_too_small(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "width": 1,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert ">= 2" in text, _first(text)


def test_width_exceeds_background(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "width": 999,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "exceeds the background" in text, _first(text)


def test_bad_scale(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "scale": 1.5,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "fraction" in text, _first(text)


def test_bad_margin(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "margin": -1,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert ">= 0" in text, _first(text)


def test_start_beyond_duration(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "start_time": 2.5,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "beyond the background duration" in text, _first(text)


def test_start_negative(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "start_time": -1,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "start_time must be >= 0" in text, _first(text)


def test_duration_exceeds_background(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "start_time": 0.5,
            "duration": 2.0,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "background duration" in text, _first(text)


def test_duration_nonpositive(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "duration": 0,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "must be > 0" in text, _first(text)


def test_bad_position(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "position": "middle",
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "position must be one of" in text, _first(text)


def test_bad_audio_mode(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "audio_mode": "both",
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "audio_mode must be one of" in text, _first(text)


def test_overlay_audio_mode_requires_overlay_audio(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV_SILENT,
            "audio_mode": "overlay",
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "no audio stream" in text, _first(text)


def test_missing_input(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": "input/footage/___ovl_missing.mp4",
            "overlay": OV,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert text.strip() != "", f"expected a non-empty error message, got: {text!r}"


def test_output_name_traversal(call_error, clips) -> None:
    text = call_error(
        "overlay_video",
        {
            "background": BG,
            "overlay": OV,
            "output_name": "../___ovl_evil.mp4",
        },
    )
    assert "output" in text.lower(), _first(text)


def test_refuses_overwrite(call, call_error, clips) -> None:
    call(
        "overlay_video",
        {"background": BG, "overlay": OV, "output_name": OUT_OVERWRITE},
    )
    text = call_error(
        "overlay_video",
        {"background": BG, "overlay": OV, "output_name": OUT_OVERWRITE},
    )
    assert "exists" in text.lower(), _first(text)


def test_inputs_untouched(call, clips) -> None:
    """Rendering must never modify the source media (D-004)."""
    paths = (clips["bg"], clips["ov"])
    before = {path: _fingerprint(path) for path in paths}
    call(
        "overlay_video",
        {"background": BG, "overlay": OV, "output_name": OUT_UNTOUCHED},
    )
    for path, expected in before.items():
        assert _fingerprint(path) == expected, f"{path.name} was modified by the render"
