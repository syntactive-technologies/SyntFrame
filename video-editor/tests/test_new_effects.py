"""Tests for the new effects (D-025): set_speed, rotate_video, flip_video,
letterbox_video, apply_vignette, apply_color_temperature, normalize_loudness
and add_echo, and (D-026): apply_film_grain, apply_tint, apply_gamma,
apply_pixelate and reverse_video — each also usable as a combine_effects type.

Renders synthetic clips into the isolated project tree (one with audio, one
video only), then drives the new tools through the in-process MCP server.
Filter choices (atempo chains, pad, transpose) are asserted against the exact
FFmpeg argv captured via ``VE_DUMP_ARGV``. Isolation and fixture generation
come from the shared conftest fixtures (``project_root``, ``media``,
``server``, ``call``, ``call_error``); every output lands in the session's
temporary project tree and is discarded with it.

Run: pytest tests/test_new_effects.py
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod

# Keeps sound that starts later than the picture in sync.
SYNC = "aresample=async=1:first_pts=0"

FIXTURE_A = "___fxn_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_C = "___fxn_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"

OUT_SPEED_F2 = "___fxn_speed_f2.mp4"
OUT_SPEED_F05 = "___fxn_speed_f05.mp4"
OUT_SPEED_F8 = "___fxn_speed_f8.mp4"
OUT_SPEED_1 = "___fxn_speed_1.mp4"
OUT_SPEED_NOAUD = "___fxn_c_speed.mp4"
OUT_ROT90 = "___fxn_rot90.mp4"
OUT_ROT180 = "___fxn_rot180.mp4"
OUT_ROT270 = "___fxn_rot270.mp4"
OUT_FLIP_H = "___fxn_flip_h.mp4"
OUT_FLIP_V = "___fxn_flip_v.mp4"
OUT_FLIP_BOTH = "___fxn_flip_both.mp4"
OUT_LB_W = "___fxn_lb_w640.mp4"
OUT_LB_H = "___fxn_lb_h480.mp4"
OUT_LB_BOTH = "___fxn_lb_640x480.mp4"
OUT_LB_NOAUD = "___fxn_c_letterboxed.mp4"
OUT_VIG_DEFAULT = "___fxn_vignette.mp4"
OUT_VIG_05 = "___fxn_vignette_05.mp4"
OUT_CT_DEFAULT = "___fxn_color_temp.mp4"
OUT_CT_3000 = "___fxn_color_temp_3000.mp4"
OUT_LN = "___fxn_loudnorm.mp4"
OUT_ECHO_DEFAULT = "___fxn_echo.mp4"
OUT_ECHO_EXPLICIT = "___fxn_echo_custom.mp4"
OUT_COMBINE_NEW = "___fxn_combine_new.mp4"
OUT_COMBINE_GEOM = "___fxn_combine_geom.mp4"
OUT_COMBINE_CT_ALIAS = "___fxn_combine_ct_alias.mp4"
OUT_OVERWRITE = "___fxn_overwrite.mp4"
OUT_GRAIN_DEFAULT = "___fxn_grain.mp4"
OUT_GRAIN_EXPLICIT = "___fxn_grain_static.mp4"
OUT_TINT_DEFAULT = "___fxn_tint.mp4"
OUT_TINT_EXPLICIT = "___fxn_tint_custom.mp4"
OUT_GAMMA_DEFAULT = "___fxn_gamma.mp4"
OUT_GAMMA_EXPLICIT = "___fxn_gamma_custom.mp4"
OUT_PIXELATE_DEFAULT = "___fxn_pixelate.mp4"
OUT_PIXELATE_EXPLICIT = "___fxn_pixelate_f8.mp4"
OUT_REVERSE_DEFAULT = "___fxn_reverse.mp4"
OUT_REVERSE_NOAUD = "___fxn_c_reversed.mp4"
OUT_COMBINE_D026 = "___fxn_combine_d026.mp4"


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


def _af(argv: list[str]) -> str:
    return argv[argv.index("-af") + 1] if "-af" in argv else ""


def _video_dims(summary: dict[str, Any]) -> tuple[int, int]:
    stream = summary["video"][0]
    return int(stream["width"]), int(stream["height"])


def _duration(payload: dict[str, Any]) -> float:
    value = payload["output_duration_seconds"]
    assert isinstance(value, (int, float))
    return float(value)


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
# set_speed
# ---------------------------------------------------------------------------


def test_speed_double(call, clips) -> None:
    payload = call(
        "set_speed",
        {"input": FIXTURE_A_POSIX, "factor": 2.0, "output_name": OUT_SPEED_F2},
    )
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_SPEED_F2}"
        and payload["output_size_bytes"] > 0
        and payload["factor"] == 2.0
    ), json.dumps(payload)
    assert 0.8 <= _duration(payload) <= 1.2, _duration(payload)
    summary = probe_out(OUT_SPEED_F2)
    assert bool(summary["video"]) and bool(summary["audio"]), json.dumps(summary)


def test_speed_double_argv(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "set_speed",
        {"input": FIXTURE_A_POSIX, "factor": 2.0, "output_name": "x_f2.mp4"},
        tmp_path,
    )
    assert "setpts=PTS/2" in _vf(argv), _vf(argv)
    assert _af(argv) == f"{SYNC},atempo=2", _af(argv)


def test_speed_half(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "set_speed",
        {"input": FIXTURE_A_POSIX, "factor": 0.5, "output_name": OUT_SPEED_F05},
        tmp_path,
    )
    assert 3.6 <= _duration(payload) <= 4.4, _duration(payload)
    assert "setpts=PTS/0.5" in _vf(argv), _vf(argv)
    assert _af(argv) == f"{SYNC},atempo=0.5", _af(argv)


def test_speed_eight_uses_atempo_chain(call, clips, tmp_path) -> None:
    # 8x = 2 * 2 * 2: atempo caps at 2.0 per stage, so the chain splits.
    payload, argv = _render_with_argv(
        call,
        "set_speed",
        {"input": FIXTURE_A_POSIX, "factor": 8, "output_name": OUT_SPEED_F8},
        tmp_path,
    )
    assert payload["factor"] == 8.0
    assert "setpts=PTS/8" in _vf(argv), _vf(argv)
    assert _af(argv) == f"{SYNC},atempo=2,atempo=2,atempo=2", _af(argv)


def test_speed_identity_is_plain_reencode(call, clips, tmp_path) -> None:
    # factor=1.0 must skip setpts and atempo entirely (no speed filters).
    payload, argv = _render_with_argv(
        call,
        "set_speed",
        {"input": FIXTURE_A_POSIX, "factor": 1.0, "output_name": OUT_SPEED_1},
        tmp_path,
    )
    assert payload["factor"] == 1.0
    assert 1.8 <= _duration(payload) <= 2.2, _duration(payload)
    assert "-vf" not in argv and "-af" not in argv, argv


def test_speed_video_only(call, clips, tmp_path) -> None:
    # No audio: the atempo chain must be dropped, video still re-timed.
    payload, argv = _render_with_argv(
        call,
        "set_speed",
        {"input": FIXTURE_C_POSIX, "factor": 2.0, "output_name": OUT_SPEED_NOAUD},
        tmp_path,
    )
    assert "setpts=PTS/2" in _vf(argv), _vf(argv)
    assert "-af" not in argv, argv
    summary = probe_out(OUT_SPEED_NOAUD)
    assert bool(summary["video"]) and not summary["audio"], json.dumps(summary)


def test_speed_bad_factors(call_error, clips) -> None:
    text = call_error(
        "set_speed", {"input": FIXTURE_A_POSIX, "factor": 0.05}
    )
    assert "between 0.1 and 10" in text, _first(text)

    text = call_error(
        "set_speed", {"input": FIXTURE_A_POSIX, "factor": "fast"}
    )
    # Rejected either by pydantic (float_parsing) or the value check.
    assert "factor" in text, _first(text)

    text = call_error(
        "set_speed", {"input": FIXTURE_A_POSIX, "factor": float("nan")}
    )
    assert "finite number" in text, _first(text)


# ---------------------------------------------------------------------------
# rotate_video
# ---------------------------------------------------------------------------


def test_rotate_90(call, clips) -> None:
    payload = call(
        "rotate_video",
        {"input": FIXTURE_A_POSIX, "angle": 90, "output_name": OUT_ROT90},
    )
    assert (
        payload["output"] == f"output/{OUT_ROT90}"
        and payload["output_size_bytes"] > 0
        and payload["angle"] == 90
    ), json.dumps(payload)
    width, height = _video_dims(probe_out(OUT_ROT90))
    assert (width, height) == (240, 320), (width, height)


def test_rotate_180(call, clips) -> None:
    payload = call(
        "rotate_video",
        {"input": FIXTURE_A_POSIX, "angle": 180, "output_name": OUT_ROT180},
    )
    assert payload["angle"] == 180, json.dumps(payload)
    width, height = _video_dims(probe_out(OUT_ROT180))
    assert (width, height) == (320, 240), (width, height)


def test_rotate_270(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "rotate_video",
        {"input": FIXTURE_A_POSIX, "angle": 270, "output_name": OUT_ROT270},
        tmp_path,
    )
    assert payload["angle"] == 270
    assert _vf(argv) == "transpose=3", _vf(argv)
    width, height = _video_dims(probe_out(OUT_ROT270))
    assert (width, height) == (240, 320), (width, height)


def test_rotate_bad_angles(call_error, clips) -> None:
    for bad in (45, 360, -90):
        text = call_error(
            "rotate_video", {"input": FIXTURE_A_POSIX, "angle": bad}
        )
        assert "one of 90, 180, 270" in text, (bad, _first(text))
    # Non-int angles are rejected either by pydantic (int parsing) or by
    # the angle check; both mention the parameter name. (The numeric string
    # "90" is valid: pydantic coerces it in lax mode.)
    for bad in (90.5, True):
        text = call_error(
            "rotate_video", {"input": FIXTURE_A_POSIX, "angle": bad}
        )
        assert "angle" in text, (bad, _first(text))


# ---------------------------------------------------------------------------
# flip_video
# ---------------------------------------------------------------------------


def test_flip_horizontal(call, clips) -> None:
    payload = call(
        "flip_video",
        {
            "input": FIXTURE_A_POSIX,
            "horizontal": True,
            "output_name": OUT_FLIP_H,
        },
    )
    assert (
        payload["output"] == f"output/{OUT_FLIP_H}"
        and payload["output_size_bytes"] > 0
        and payload["horizontal"] is True
        and payload["vertical"] is False
    ), json.dumps(payload)


def test_flip_vertical_and_both(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "flip_video",
        {"input": FIXTURE_A_POSIX, "vertical": True, "output_name": OUT_FLIP_V},
        tmp_path,
    )
    assert payload["horizontal"] is False and payload["vertical"] is True
    assert _vf(argv) == "vflip", _vf(argv)

    payload, argv = _render_with_argv(
        call,
        "flip_video",
        {
            "input": FIXTURE_A_POSIX,
            "horizontal": True,
            "vertical": True,
            "output_name": OUT_FLIP_BOTH,
        },
        tmp_path,
    )
    assert _vf(argv) == "hflip,vflip", _vf(argv)


def test_flip_neither(call_error, clips) -> None:
    text = call_error(
        "flip_video", {"input": FIXTURE_A_POSIX}
    )
    assert "at least one of horizontal or vertical" in text, _first(text)


# ---------------------------------------------------------------------------
# letterbox_video
# ---------------------------------------------------------------------------


def test_letterbox_width(call, clips, tmp_path) -> None:
    # 320x240 -> width 640 keeps the 4:3 ratio -> exactly 640x480.
    payload, argv = _render_with_argv(
        call,
        "letterbox_video",
        {
            "input": FIXTURE_A_POSIX,
            "width": 640,
            "output_name": OUT_LB_W,
        },
        tmp_path,
    )
    assert (
        payload["output"] == f"output/{OUT_LB_W}"
        and payload["output_size_bytes"] > 0
        and payload["frame"] == {"width": 640, "height": 480}
    ), json.dumps(payload)
    assert (
        _vf(argv)
        == "pad=640:480:(ow-iw)/2:(oh-ih)/2:color=black"
    ), _vf(argv)
    width, height = _video_dims(probe_out(OUT_LB_W))
    assert (width, height) == (640, 480), (width, height)


def test_letterbox_height_and_both(call, clips) -> None:
    payload = call(
        "letterbox_video",
        {
            "input": FIXTURE_A_POSIX,
            "height": 480,
            "output_name": OUT_LB_H,
        },
    )
    assert payload["frame"] == {"width": 640, "height": 480}, json.dumps(payload)

    payload = call(
        "letterbox_video",
        {
            "input": FIXTURE_A_POSIX,
            "width": 640,
            "height": 480,
            "output_name": OUT_LB_BOTH,
        },
    )
    assert payload["frame"] == {"width": 640, "height": 480}, json.dumps(payload)


def test_letterbox_video_only(call, clips) -> None:
    payload = call(
        "letterbox_video",
        {
            "input": FIXTURE_C_POSIX,
            "width": 480,
            "output_name": OUT_LB_NOAUD,
        },
    )
    assert payload["output_size_bytes"] > 0, json.dumps(payload)
    summary = probe_out(OUT_LB_NOAUD)
    assert not summary["audio"], json.dumps(summary)


def test_letterbox_errors(call_error, clips) -> None:
    text = call_error(
        "letterbox_video", {"input": FIXTURE_A_POSIX}
    )
    assert "at least one of width or height" in text, _first(text)

    # 200x150 would shrink the 320x240 source: letterbox never crops.
    text = call_error(
        "letterbox_video",
        {"input": FIXTURE_A_POSIX, "width": 200, "output_name": "x.mp4"},
    )
    assert "only adds black bars" in text, _first(text)

    text = call_error(
        "letterbox_video",
        {"input": FIXTURE_A_POSIX, "width": "wide", "output_name": "x.mp4"},
    )
    assert "width" in text and "integer" in text, _first(text)


# ---------------------------------------------------------------------------
# apply_vignette
# ---------------------------------------------------------------------------


def test_vignette_default(call, clips) -> None:
    payload = call(
        "apply_vignette",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_VIG_DEFAULT},
    )
    assert (
        payload["output"] == f"output/{OUT_VIG_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and payload["angle"] == pytest.approx(math.pi / 5)
    ), json.dumps(payload)


def test_vignette_explicit(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_vignette",
        {
            "input": FIXTURE_A_POSIX,
            "angle": 0.5,
            "output_name": OUT_VIG_05,
        },
        tmp_path,
    )
    assert payload["angle"] == 0.5
    assert _vf(argv) == "vignette=angle=0.5", _vf(argv)


def test_vignette_bad_angles(call_error, clips) -> None:
    text = call_error(
        "apply_vignette", {"input": FIXTURE_A_POSIX, "angle": 0}
    )
    assert "positive angle" in text, _first(text)

    text = call_error(
        "apply_vignette", {"input": FIXTURE_A_POSIX, "angle": 4.0}
    )
    assert "up to pi" in text, _first(text)

    text = call_error(
        "apply_vignette", {"input": FIXTURE_A_POSIX, "angle": "dark"}
    )
    # Rejected either by pydantic (float_parsing) or the value check.
    assert "angle" in text, _first(text)


# ---------------------------------------------------------------------------
# apply_color_temperature
# ---------------------------------------------------------------------------


def test_color_temperature_default(call, clips) -> None:
    payload = call(
        "apply_color_temperature",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_CT_DEFAULT},
    )
    assert (
        payload["output"] == f"output/{OUT_CT_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and payload["temperature"] == 6500.0
    ), json.dumps(payload)
    summary = probe_out(OUT_CT_DEFAULT)
    assert bool(summary["audio"]), json.dumps(summary)


def test_color_temperature_explicit(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_color_temperature",
        {
            "input": FIXTURE_A_POSIX,
            "temperature": 3000,
            "output_name": OUT_CT_3000,
        },
        tmp_path,
    )
    assert payload["temperature"] == 3000.0
    assert _vf(argv) == "colortemperature=temperature=3000", _vf(argv)


def test_color_temperature_bad_values(call_error, clips) -> None:
    text = call_error(
        "apply_color_temperature",
        {"input": FIXTURE_A_POSIX, "temperature": 500},
    )
    assert "between 1000 and 40000" in text, _first(text)

    text = call_error(
        "apply_color_temperature",
        {"input": FIXTURE_A_POSIX, "temperature": "warm"},
    )
    # Rejected either by pydantic (float_parsing) or the value check.
    assert "temperature" in text, _first(text)


# ---------------------------------------------------------------------------
# normalize_loudness
# ---------------------------------------------------------------------------


def test_normalize_loudness(call, clips) -> None:
    payload = call(
        "normalize_loudness",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_LN},
    )
    assert (
        payload["output"] == f"output/{OUT_LN}"
        and payload["output_size_bytes"] > 0
    ), json.dumps(payload)
    summary = probe_out(OUT_LN)
    assert bool(summary["video"]) and bool(summary["audio"]), json.dumps(summary)
    # Audio-only tool: the picture must be stream-copied (same codec; the
    # testsrc fixture is encoded with libx264).
    assert summary["video"][0]["codec"] == "h264"


def test_normalize_loudness_no_audio(call_error, clips) -> None:
    text = call_error(
        "normalize_loudness", {"input": FIXTURE_C_POSIX}
    )
    assert "no audio stream" in text, _first(text)


# ---------------------------------------------------------------------------
# add_echo
# ---------------------------------------------------------------------------


def test_echo_defaults(call, clips) -> None:
    payload = call(
        "add_echo",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_ECHO_DEFAULT},
    )
    assert (
        payload["output"] == f"output/{OUT_ECHO_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and payload["in_delay_ms"] == 800
        and payload["decay"] == 0.88
        and payload["out_delay_ms"] == 60
        and payload["out_decay"] == 0.4
    ), json.dumps(payload)
    summary = probe_out(OUT_ECHO_DEFAULT)
    assert bool(summary["audio"]), json.dumps(summary)


def test_echo_explicit(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "add_echo",
        {
            "input": FIXTURE_A_POSIX,
            "in_delay_ms": 250,
            "decay": 0.6,
            "out_delay_ms": 40,
            "out_decay": 0.25,
            "output_name": OUT_ECHO_EXPLICIT,
        },
        tmp_path,
    )
    assert payload["in_delay_ms"] == 250 and payload["decay"] == 0.6
    assert payload["out_delay_ms"] == 40 and payload["out_decay"] == 0.25
    assert _af(argv) == "aecho=delays='250,40':decays='0.6,0.25'", _af(argv)


def test_echo_no_audio(call_error, clips) -> None:
    text = call_error("add_echo", {"input": FIXTURE_C_POSIX})
    assert "no audio stream" in text, _first(text)


def test_echo_bad_params(call_error, clips) -> None:
    text = call_error(
        "add_echo", {"input": FIXTURE_A_POSIX, "in_delay_ms": 0}
    )
    assert "between 1 and 10000" in text, _first(text)

    text = call_error(
        "add_echo", {"input": FIXTURE_A_POSIX, "in_delay_ms": "fast"}
    )
    # Rejected either by pydantic (int parsing) or the value check.
    assert "in_delay_ms" in text, _first(text)

    text = call_error(
        "add_echo", {"input": FIXTURE_A_POSIX, "decay": 0.0}
    )
    assert "> 0 and <= 1" in text, _first(text)

    text = call_error(
        "add_echo", {"input": FIXTURE_A_POSIX, "decay": 3.0}
    )
    assert "> 0 and <= 1" in text, _first(text)

    text = call_error(
        "add_echo", {"input": FIXTURE_A_POSIX, "out_decay": -1}
    )
    assert "> 0 and <= 1" in text, _first(text)


# ---------------------------------------------------------------------------
# D-026: apply_film_grain, apply_tint, apply_gamma, apply_pixelate,
# reverse_video
# ---------------------------------------------------------------------------


def test_grain_defaults(call, clips) -> None:
    payload = call(
        "apply_film_grain",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_GRAIN_DEFAULT},
    )
    assert (
        payload["output"] == f"output/{OUT_GRAIN_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and payload["strength"] == 10.0
        and payload["temporal"] is True
    ), json.dumps(payload)
    summary = probe_out(OUT_GRAIN_DEFAULT)
    assert summary["video"], json.dumps(summary)


def test_grain_explicit(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_film_grain",
        {
            "input": FIXTURE_A_POSIX,
            "strength": 25,
            "temporal": False,
            "output_name": OUT_GRAIN_EXPLICIT,
        },
        tmp_path,
    )
    assert payload["strength"] == 25 and payload["temporal"] is False
    assert _vf(argv) == "noise=alls=25:allf=u", _vf(argv)


def test_grain_bad_params(call_error, clips) -> None:
    text = call_error(
        "apply_film_grain", {"input": FIXTURE_A_POSIX, "strength": 0}
    )
    assert "between 1 and 100" in text, _first(text)

    text = call_error(
        "apply_film_grain", {"input": FIXTURE_A_POSIX, "strength": 101}
    )
    assert "between 1 and 100" in text, _first(text)

    text = call_error(
        "apply_film_grain", {"input": FIXTURE_A_POSIX, "strength": "grain"}
    )
    # Rejected either by pydantic (float parsing) or the value check.
    assert "strength" in text, _first(text)

    text = call_error(
        "apply_film_grain", {"input": FIXTURE_A_POSIX, "temporal": "sometimes"}
    )
    assert "temporal" in text, _first(text)


def test_tint_defaults(call, clips) -> None:
    payload = call(
        "apply_tint",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_TINT_DEFAULT},
    )
    assert (
        payload["output"] == f"output/{OUT_TINT_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and payload["hue"] == 20.0
        and payload["saturation"] == 1.0
        and payload["lightness"] == 0.5
    ), json.dumps(payload)


def test_tint_explicit(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_tint",
        {
            "input": FIXTURE_A_POSIX,
            "hue": 180,
            "saturation": 0.8,
            "lightness": 0.3,
            "output_name": OUT_TINT_EXPLICIT,
        },
        tmp_path,
    )
    assert payload["hue"] == 180 and payload["saturation"] == 0.8
    assert payload["lightness"] == 0.3
    assert (
        _vf(argv) == "colorize=hue=180:saturation=0.8:lightness=0.3"
    ), _vf(argv)


def test_tint_bad_params(call_error, clips) -> None:
    text = call_error("apply_tint", {"input": FIXTURE_A_POSIX, "hue": 361})
    assert "between 0 and 360" in text, _first(text)

    text = call_error("apply_tint", {"input": FIXTURE_A_POSIX, "hue": "warm"})
    # Rejected either by pydantic (float parsing) or the value check.
    assert "hue" in text, _first(text)

    text = call_error(
        "apply_tint", {"input": FIXTURE_A_POSIX, "saturation": 2}
    )
    assert "between 0 and 1" in text, _first(text)

    text = call_error(
        "apply_tint", {"input": FIXTURE_A_POSIX, "lightness": -0.1}
    )
    assert "between 0 and 1" in text, _first(text)


def test_gamma_defaults(call, clips) -> None:
    payload = call(
        "apply_gamma",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_GAMMA_DEFAULT},
    )
    assert (
        payload["output"] == f"output/{OUT_GAMMA_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and payload["gamma"] == 1.0
        and payload["red"] == 1.0
        and payload["green"] == 1.0
        and payload["blue"] == 1.0
    ), json.dumps(payload)


def test_gamma_explicit(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_gamma",
        {
            "input": FIXTURE_A_POSIX,
            "gamma": 0.8,
            "red": 0.6,
            "output_name": OUT_GAMMA_EXPLICIT,
        },
        tmp_path,
    )
    assert payload["gamma"] == 0.8 and payload["red"] == 0.6
    assert payload["green"] == 0.8 and payload["blue"] == 0.8
    assert (
        _vf(argv)
        == "lutyuv=y='255*pow(val/255,0.6)':"
        "u='255*pow(val/255,0.8)':v='255*pow(val/255,0.8)'"
    ), _vf(argv)


def test_gamma_bad_params(call_error, clips) -> None:
    text = call_error("apply_gamma", {"input": FIXTURE_A_POSIX, "gamma": 0})
    assert "between 0.1 and 9.99" in text, _first(text)

    text = call_error("apply_gamma", {"input": FIXTURE_A_POSIX, "gamma": 10})
    assert "between 0.1 and 9.99" in text, _first(text)

    text = call_error(
        "apply_gamma", {"input": FIXTURE_A_POSIX, "gamma": "dim"}
    )
    # Rejected either by pydantic (float parsing) or the value check.
    assert "gamma" in text, _first(text)


def test_pixelate_defaults(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_pixelate",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_PIXELATE_DEFAULT},
        tmp_path,
    )
    assert (
        payload["output"] == f"output/{OUT_PIXELATE_DEFAULT}"
        and payload["output_size_bytes"] > 0
        and payload["factor"] == 16
    ), json.dumps(payload)
    # 320x240 / 16 -> 20x15 intermediate frame, upscaled back to 320x240.
    assert (
        _vf(argv)
        == "scale=20:15:flags=neighbor,scale=320:240:flags=neighbor"
    ), _vf(argv)


def test_pixelate_factor_8(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "apply_pixelate",
        {
            "input": FIXTURE_A_POSIX,
            "factor": 8,
            "output_name": OUT_PIXELATE_EXPLICIT,
        },
        tmp_path,
    )
    assert payload["factor"] == 8
    assert (
        _vf(argv)
        == "scale=40:30:flags=neighbor,scale=320:240:flags=neighbor"
    ), _vf(argv)


def test_pixelate_bad_params(call_error, clips) -> None:
    text = call_error(
        "apply_pixelate", {"input": FIXTURE_A_POSIX, "factor": 1}
    )
    assert "between 2 and 64" in text, _first(text)

    text = call_error(
        "apply_pixelate", {"input": FIXTURE_A_POSIX, "factor": 65}
    )
    assert "between 2 and 64" in text, _first(text)

    text = call_error(
        "apply_pixelate", {"input": FIXTURE_A_POSIX, "factor": True}
    )
    # Rejected either by pydantic (bool is not an int) or the integer check.
    assert "factor" in text, _first(text)

    text = call_error(
        "apply_pixelate", {"input": FIXTURE_A_POSIX, "factor": 16.5}
    )
    assert "factor" in text, _first(text)

    text = call_error(
        "apply_pixelate", {"input": FIXTURE_A_POSIX, "factor": "soft"}
    )
    assert "factor" in text, _first(text)


def test_reverse_defaults(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "reverse_video",
        {"input": FIXTURE_A_POSIX, "output_name": OUT_REVERSE_DEFAULT},
        tmp_path,
    )
    assert (
        payload["output"] == f"output/{OUT_REVERSE_DEFAULT}"
        and payload["output_size_bytes"] > 0
    ), json.dumps(payload)
    assert _vf(argv) == "reverse", _vf(argv)
    assert re.fullmatch(rf"{SYNC},apad=whole_dur=[0-9.]+,areverse", _af(argv)), _af(argv)
    summary = probe_out(OUT_REVERSE_DEFAULT)
    assert bool(summary["audio"]), json.dumps(summary)
    assert 1.5 < _duration(payload) < 2.5, json.dumps(payload)


def test_reverse_video_only(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "reverse_video",
        {"input": FIXTURE_C_POSIX, "output_name": OUT_REVERSE_NOAUD},
        tmp_path,
    )
    assert (
        payload["output"] == f"output/{OUT_REVERSE_NOAUD}"
        and payload["output_size_bytes"] > 0
    ), json.dumps(payload)
    assert _vf(argv) == "reverse", _vf(argv)
    assert "-af" not in argv, argv
    summary = probe_out(OUT_REVERSE_NOAUD)
    assert not summary["audio"], json.dumps(summary)


# ---------------------------------------------------------------------------
# combine_effects with the new types
# ---------------------------------------------------------------------------


def test_combine_new_types(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "speed", "factor": 2},
                {"type": "vignette"},
                {"type": "colortemperature", "temperature": 3200},
                {"type": "echo", "decay": 0.5},
            ],
            "output_name": OUT_COMBINE_NEW,
        },
        tmp_path,
    )
    assert (
        payload["output"] == f"output/{OUT_COMBINE_NEW}"
        and payload["output_size_bytes"] > 0
        and payload["effects_applied"]
        == ["speed", "vignette", "colortemperature", "echo"]
    ), json.dumps(payload)
    assert "setpts=PTS/2" in _vf(argv), _vf(argv)
    assert "vignette=angle=" in _vf(argv), _vf(argv)
    assert "colortemperature=temperature=3200" in _vf(argv), _vf(argv)
    assert "atempo=2" in _af(argv), _af(argv)
    assert "aecho=delays='800,60':decays='0.5,0.4'" in _af(argv), _af(argv)
    # Speed halves the 2 s source to ~1 s; the aecho tail extends the audio
    # by the max delay (~0.8 s), so the container is ~1.8 s.
    assert 1.7 <= _duration(payload) <= 1.9, _duration(payload)


def test_combine_color_temperature_alias(call, clips, tmp_path) -> None:
    # ``color_temperature`` (matching the standalone tool name) is accepted
    # as an alias for the canonical ``colortemperature`` spec type and
    # produces the identical filter.
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [{"type": "color_temperature", "temperature": 3200}],
            "output_name": OUT_COMBINE_CT_ALIAS,
        },
        tmp_path,
    )
    assert (
        payload["output"] == f"output/{OUT_COMBINE_CT_ALIAS}"
        and payload["output_size_bytes"] > 0
        and payload["effects_applied"] == ["colortemperature"]
    ), json.dumps(payload)
    assert "colortemperature=temperature=3200" in _vf(argv), _vf(argv)


def test_combine_geometry_chain(call, clips) -> None:
    # rotate -> flip -> letterbox(width 640): letterbox computes the frame
    # from the 320x240 source, so the final canvas is exactly 640x480.
    payload = call(
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "rotate", "angle": 90},
                {"type": "flip", "horizontal": True},
                {"type": "letterbox", "width": 640},
            ],
            "output_name": OUT_COMBINE_GEOM,
        },
    )
    assert (
        payload["output_size_bytes"] > 0
        and payload["effects_applied"]
        == ["rotate", "flip", "letterbox"]
    ), json.dumps(payload)
    width, height = _video_dims(probe_out(OUT_COMBINE_GEOM))
    assert (width, height) == (640, 480), (width, height)


def test_combine_loudnorm_and_echo_need_audio(call_error, clips) -> None:
    text = call_error(
        "combine_effects",
        {
            "input": FIXTURE_C_POSIX,
            "effects": [{"type": "loudnorm"}],
        },
    )
    assert "(loudnorm) needs an audio stream" in text, _first(text)

    text = call_error(
        "combine_effects",
        {
            "input": FIXTURE_C_POSIX,
            "effects": [{"type": "echo"}],
        },
    )
    assert "(echo) needs an audio stream" in text, _first(text)


def test_combine_speed_identity_skips_filters(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "color", "brightness": 0.05},
                {"type": "speed", "factor": 1.0},
            ],
            "output_name": "___fxn_combine_speed1.mp4",
        },
        tmp_path,
    )
    assert payload["effects_applied"] == ["color", "speed"]
    assert "setpts" not in _vf(argv), _vf(argv)
    assert "-af" not in argv, argv


def test_combine_new_type_errors(call_error, clips) -> None:
    text = call_error(
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "flip"},
            ],
        },
    )
    assert "at least one of horizontal or vertical" in text, _first(text)

    text = call_error(
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "rotate", "angle": 45},
            ],
        },
    )
    assert "one of 90, 180, 270" in text, _first(text)

    text = call_error(
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "speed", "factor": 50},
            ],
        },
    )
    assert "between 0.1 and 10" in text, _first(text)

    # The unknown-type message now lists all 19 supported types.
    text = call_error(
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "shimmer"},
            ],
        },
    )
    expected = (
        "color, fade, scale, volume, blur, sharpen, "
        "speed, rotate, flip, letterbox, vignette, "
        "colortemperature, loudnorm, echo, "
        "grain, tint, gamma, pixelate, reverse"
    )
    assert expected in text, _first(text)


def test_combine_d026_types(call, clips, tmp_path) -> None:
    payload, argv = _render_with_argv(
        call,
        "combine_effects",
        {
            "input": FIXTURE_A_POSIX,
            "effects": [
                {"type": "grain", "strength": 10, "temporal": False},
                {"type": "tint", "hue": 90},
                {"type": "gamma", "gamma": 0.7},
                {"type": "pixelate", "factor": 16},
                {"type": "reverse"},
            ],
            "output_name": OUT_COMBINE_D026,
        },
        tmp_path,
    )
    assert (
        payload["output"] == f"output/{OUT_COMBINE_D026}"
        and payload["output_size_bytes"] > 0
        and payload["effects_applied"]
        == ["grain", "tint", "gamma", "pixelate", "reverse"]
    ), json.dumps(payload)
    vf = _vf(argv)
    assert "noise=alls=10:allf=u" in vf, vf
    assert "colorize=hue=90:saturation=1:lightness=0.5" in vf, vf
    assert (
        "lutyuv=y='255*pow(val/255,0.7)':"
        "u='255*pow(val/255,0.7)':v='255*pow(val/255,0.7)'" in vf
    ), vf
    assert "scale=20:15:flags=neighbor" in vf, vf
    assert vf.endswith(",reverse"), vf
    assert re.fullmatch(rf"{SYNC},apad=whole_dur=[0-9.]+,areverse", _af(argv)), _af(argv)


# ---------------------------------------------------------------------------
# cross-cutting guards
# ---------------------------------------------------------------------------


def test_new_tool_refuses_overwrite(call, call_error, clips) -> None:
    call(
        "letterbox_video",
        {
            "input": FIXTURE_A_POSIX,
            "width": 640,
            "output_name": OUT_OVERWRITE,
        },
    )
    text = call_error(
        "letterbox_video",
        {
            "input": FIXTURE_A_POSIX,
            "width": 640,
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "already exists" in text, _first(text)


def test_new_tool_traversal(call_error, clips) -> None:
    text = call_error(
        "set_speed",
        {
            "input": FIXTURE_A_POSIX,
            "factor": 2.0,
            "output_name": "sub/speed.mp4",
        },
    )
    assert "bare filename" in text, _first(text)
