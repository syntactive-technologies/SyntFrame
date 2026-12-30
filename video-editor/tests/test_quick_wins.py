"""Tests for the quick-win tools: blur_region, extract_audio, apply_hue,
deinterlace, and named combine_effects presets (cinematic/social/vhs/bw).

Renders synthetic clips into the isolated project tree (one with audio, one
video only, one audio only), then drives the new tools through the
in-process MCP server. Filter choices are asserted against the exact FFmpeg
argv captured via ``VE_DUMP_ARGV``. Isolation and fixture generation come
from the shared conftest fixtures (``project_root``, ``media``, ``server``,
``call``, ``call_error``); every output lands in the session's temporary
project tree and is discarded with it.

Run: pytest tests/test_quick_wins.py
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod

FIXTURE_A = "___qw_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_C = "___qw_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_AUDIO = "___qw_audio_only.m4a"  # 2 s, audio only (no video)
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"
FIXTURE_AUDIO_POSIX = f"input/footage/{FIXTURE_AUDIO}"

OUT_REGION_BLUR = "___qw_a_region_blurred.mp4"
OUT_REGION_PIX = "___qw_region_pixelated.mp4"
OUT_REGION_OVERWRITE = "___qw_region_overwrite.mp4"
OUT_AUDIO_DEFAULT = "___qw_a_audio.mp3"
OUT_AUDIO_M4A = "___qw_a_audio.m4a"
OUT_AUDIO_WAV = "___qw_a_audio.wav"
OUT_AUDIO_FROM_AUDIO = "___qw_audio_only_audio.mp3"
OUT_HUE_DEFAULT = "___qw_a_hue.mp4"
OUT_HUE_CUSTOM = "___qw_a_hue_custom.mp4"
OUT_DEINTERLACE = "___qw_a_deinterlaced.mp4"
OUT_COMBINE_HUE_DEINT = "___qw_combine_hue_deint.mp4"
OUT_PRESET_CINEMATIC = "___qw_preset_cinematic.mp4"
OUT_PRESET_VHS = "___qw_preset_vhs.mp4"
OUT_PRESET_BW_SHARPEN = "___qw_preset_bw_sharpen.mp4"
OUT_PRESET_ONLY = "___qw_preset_only.mp4"


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


def _render_with_argv(
    call, tool: str, args: dict[str, Any], tmp_path: Path
) -> tuple[dict[str, Any], list[str]]:
    """Run the tool with ``VE_DUMP_ARGV`` capturing the exact FFmpeg argv."""
    dump = tmp_path / "argv.json"
    old = os.environ.get("VE_DUMP_ARGV")
    os.environ["VE_DUMP_ARGV"] = str(dump)
    try:
        payload = call(tool, args)
    finally:
        if old is None:
            os.environ.pop("VE_DUMP_ARGV", None)
        else:
            os.environ["VE_DUMP_ARGV"] = old
    argv = json.loads(dump.read_text(encoding="utf-8"))
    return payload, argv


def _vf(argv: list[str]) -> str:
    return argv[argv.index("-vf") + 1] if "-vf" in argv else ""


def _fc(argv: list[str]) -> str:
    return argv[argv.index("-filter_complex") + 1] if "-filter_complex" in argv else ""


def _duration(payload: dict[str, Any]) -> float:
    value = payload["output_duration_seconds"]
    assert isinstance(value, (int, float))
    return float(value)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the three fixture clips (audio+video, video only, audio only)."""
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
        "audio": media.generate(
            [
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:a", "aac", "-b:a", "128k",
            ],
            dest="footage",
            name=FIXTURE_AUDIO,
        ),
    }


def test_fixture_creation(clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# ---------------------------------------------------------------------------
# blur_region
# ---------------------------------------------------------------------------


def test_blur_region_blur_default_name(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "blur_region",
        {"input": FIXTURE_A_POSIX, "x": 5, "y": 5,
         "width": 50, "height": 40, "sigma": 6},
        tmp_path,
    )
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_REGION_BLUR}"
        and payload["output_size_bytes"] > 0
    ), json.dumps(payload)
    assert payload["region"] == {
        "x": 5, "y": 5, "width": 50, "height": 40, "mode": "blur",
    }, json.dumps(payload)
    assert payload["sigma"] == 6.0
    fc = _fc(argv)
    assert "crop=50:40:5:5,gblur=sigma=6[region]" in fc, fc
    assert "[0:v][region]overlay=5:5[out]" in fc, fc
    assert "-map" in argv and "[out]" in argv, argv
    assert 1.8 <= _duration(payload) <= 2.2, _duration(payload)
    summary = probe_out(OUT_REGION_BLUR)
    assert bool(summary["video"]) and bool(summary["audio"]), json.dumps(summary)


def test_blur_region_pixelate(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "blur_region",
        {"input": FIXTURE_A_POSIX, "x": 10, "y": 10, "width": 100,
         "height": 80, "mode": "pixelate", "factor": 8,
         "output_name": OUT_REGION_PIX},
        tmp_path,
    )
    assert payload["output"] == f"output/{OUT_REGION_PIX}", json.dumps(payload)
    assert payload["region"] == {
        "x": 10, "y": 10, "width": 100, "height": 80, "mode": "pixelate",
    }, json.dumps(payload)
    assert payload["factor"] == 8
    fc = _fc(argv)
    # 100//8=12, 80//8=10 downscale, then back to the crop size.
    assert (
        "crop=100:80:10:10,scale=12:10:flags=neighbor,"
        "scale=100:80:flags=neighbor[region]" in fc
    ), fc
    assert "overlay=10:10" in fc, fc


def test_blur_region_bounds_error(call, clips, call_error) -> None:
    text = call_error(
        "blur_region",
        {"input": FIXTURE_A_POSIX, "x": 10, "y": 10,
         "width": 320, "height": 80},
    )
    assert "exceeds the source width" in _first(text), text


def test_blur_region_bad_mode(call, clips, call_error) -> None:
    text = call_error(
        "blur_region",
        {"input": FIXTURE_A_POSIX, "x": 0, "y": 0, "width": 10,
         "height": 10, "mode": "smear"},
    )
    assert "must be 'blur' or 'pixelate'" in _first(text), text


def test_blur_region_no_video(call, clips, call_error) -> None:
    text = call_error(
        "blur_region",
        {"input": FIXTURE_AUDIO_POSIX, "x": 0, "y": 0,
         "width": 10, "height": 10},
    )
    assert "has no video stream" in _first(text), text


def test_blur_region_refuses_overwrite(call, clips, call_error) -> None:
    args = {"input": FIXTURE_A_POSIX, "x": 0, "y": 0, "width": 10,
            "height": 10, "output_name": OUT_REGION_OVERWRITE}
    call("blur_region", args)
    text = call_error("blur_region", args)
    assert "already exists" in _first(text), text


# ---------------------------------------------------------------------------
# extract_audio
# ---------------------------------------------------------------------------


def test_extract_audio_default_mp3(call, clips) -> None:
    payload = call("extract_audio", {"input": FIXTURE_A_POSIX})
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_AUDIO_DEFAULT}"
        and payload["output_size_bytes"] > 0
    ), json.dumps(payload)
    assert payload["method"] == "re-encode"
    assert payload["audio_codec"] == "mp3"
    summary = probe_out(OUT_AUDIO_DEFAULT)
    assert not summary["video"], json.dumps(summary)
    assert bool(summary["audio"]), json.dumps(summary)
    assert summary["audio"][0]["codec"] == "mp3", json.dumps(summary)


def test_extract_audio_stream_copy_m4a(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "extract_audio",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_AUDIO_M4A},
        tmp_path,
    )
    assert payload["method"] == "copy", json.dumps(payload)
    assert payload["audio_codec"] == "aac"
    assert "-vn" in argv, argv
    idx = argv.index("-c:a")
    assert argv[idx + 1] == "copy", argv
    summary = probe_out(OUT_AUDIO_M4A)
    assert not summary["video"], json.dumps(summary)


def test_extract_audio_wav_reencodes_pcm(call, clips) -> None:
    payload = call(
        "extract_audio",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_AUDIO_WAV},
    )
    assert payload["method"] == "re-encode", json.dumps(payload)
    assert payload["audio_codec"] == "pcm_s16le"
    summary = probe_out(OUT_AUDIO_WAV)
    assert summary["audio"][0]["codec"] == "pcm_s16le", json.dumps(summary)


def test_extract_audio_from_audio_input(call, clips) -> None:
    payload = call("extract_audio", {"input": FIXTURE_AUDIO_POSIX})
    assert payload["output"] == f"output/{OUT_AUDIO_FROM_AUDIO}", json.dumps(payload)
    assert payload["method"] == "re-encode"
    summary = probe_out(OUT_AUDIO_FROM_AUDIO)
    assert not summary["video"] and bool(summary["audio"]), json.dumps(summary)


def test_extract_audio_no_audio(call, clips, call_error) -> None:
    text = call_error("extract_audio", {"input": FIXTURE_C_POSIX})
    assert "has no audio stream" in _first(text), text


def test_extract_audio_bad_extension(call, clips, call_error) -> None:
    text = call_error(
        "extract_audio",
        {"input": FIXTURE_A_POSIX, "output_name": "___qw_a_audio.xyz"},
    )
    assert "unsupported audio extension" in _first(text), text


# ---------------------------------------------------------------------------
# apply_hue
# ---------------------------------------------------------------------------


def test_apply_hue_default(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call, "apply_hue", {"input": FIXTURE_A_POSIX}, tmp_path
    )
    assert payload["output"] == f"output/{OUT_HUE_DEFAULT}", json.dumps(payload)
    assert payload["hue"] == 0.0
    assert payload["saturation"] == 1.0
    assert payload["brightness"] == 0.0
    assert _vf(argv) == "hue=h=0:s=1:b=0", _vf(argv)


def test_apply_hue_custom(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_hue",
        {"input": FIXTURE_A_POSIX, "hue": 90, "saturation": 0.5,
         "brightness": -0.2, "output_name": OUT_HUE_CUSTOM},
        tmp_path,
    )
    assert payload["hue"] == 90.0
    assert payload["saturation"] == 0.5
    assert payload["brightness"] == -0.2
    assert _vf(argv) == "hue=h=90:s=0.5:b=-0.2", _vf(argv)


def test_apply_hue_out_of_range(call, clips, call_error) -> None:
    text = call_error(
        "apply_hue", {"input": FIXTURE_A_POSIX, "hue": 400}
    )
    assert "between -360.0 and 360.0" in _first(text), text
    text = call_error(
        "apply_hue", {"input": FIXTURE_A_POSIX, "saturation": 2.0}
    )
    assert "between -1.0 and 1.0" in _first(text), text


# ---------------------------------------------------------------------------
# deinterlace
# ---------------------------------------------------------------------------


def test_deinterlace(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call, "deinterlace", {"input": FIXTURE_A_POSIX}, tmp_path
    )
    assert payload["output"] == f"output/{OUT_DEINTERLACE}", json.dumps(payload)
    assert _vf(argv) == "yadif", _vf(argv)
    summary = probe_out(OUT_DEINTERLACE)
    assert bool(summary["video"]) and bool(summary["audio"]), json.dumps(summary)


def test_deinterlace_no_video(call, clips, call_error) -> None:
    text = call_error("deinterlace", {"input": FIXTURE_AUDIO_POSIX})
    assert "has no video stream" in _first(text), text


# ---------------------------------------------------------------------------
# combine_effects: hue / deinterlace types
# ---------------------------------------------------------------------------


def test_combine_hue_and_deinterlace(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {"input": FIXTURE_A_POSIX,
         "effects": [{"type": "hue", "hue": 45}, {"type": "deinterlace"}],
         "output_name": OUT_COMBINE_HUE_DEINT},
        tmp_path,
    )
    assert payload["effects_applied"] == ["hue", "deinterlace"], json.dumps(payload)
    assert _vf(argv) == "hue=h=45:s=1:b=0,yadif", _vf(argv)


# ---------------------------------------------------------------------------
# combine_effects: presets
# ---------------------------------------------------------------------------


def test_combine_preset_cinematic(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "preset": "cinematic",
         "output_name": OUT_PRESET_CINEMATIC},
        tmp_path,
    )
    assert payload["preset"] == "cinematic", json.dumps(payload)
    assert payload["effects_applied"] == [
        "colortemperature", "color", "vignette",
    ], json.dumps(payload)
    assert _vf(argv) == (
        "colortemperature=temperature=5600,"
        "eq=brightness=0.0:contrast=1.15:saturation=0.9,"
        f"vignette=angle={math.pi / 5}"
    ), _vf(argv)


def test_combine_preset_vhs(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "preset": "vhs",
         "output_name": OUT_PRESET_VHS},
        tmp_path,
    )
    assert payload["effects_applied"] == ["color", "hue", "grain"], json.dumps(payload)
    assert "hue=h=0:s=0.9:b=0" in _vf(argv), _vf(argv)


def test_combine_preset_appends_explicit_effects(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "preset": "bw",
         "effects": [{"type": "sharpen", "amount": 1.5}],
         "output_name": OUT_PRESET_BW_SHARPEN},
        tmp_path,
    )
    assert payload["effects_applied"] == ["color", "sharpen"], json.dumps(payload)
    assert _vf(argv) == (
        "eq=brightness=0.0:contrast=1.0:saturation=0.0,"
        "unsharp=luma_msize_x=5:luma_msize_y=5:luma_amount=1.5"
    ), _vf(argv)


def test_combine_preset_only_no_effects_key(call, clips) -> None:
    payload = call(
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "preset": "bw",
         "output_name": OUT_PRESET_ONLY},
    )
    assert payload["preset"] == "bw", json.dumps(payload)
    assert payload["effects_applied"] == ["color"], json.dumps(payload)


def test_combine_unknown_preset(call, clips, call_error) -> None:
    text = call_error(
        "combine_effects",
        {"input": FIXTURE_A_POSIX, "preset": "noir"},
    )
    assert "unknown preset" in _first(text), text


def test_combine_no_preset_no_effects(call, clips, call_error) -> None:
    text = call_error("combine_effects", {"input": FIXTURE_A_POSIX})
    assert "at least one effect" in _first(text), text
