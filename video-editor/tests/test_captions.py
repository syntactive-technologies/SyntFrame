"""Caption-tool tests: fixture generation + in-process tool calls.

Generates two synthetic clips into the isolated footage tree (one with audio,
one video only) via the shared ``media`` factory, then drives add_captions
through the in-process MCP server (no transport needed): multi-caption
renders, custom styles, special characters, duration clamping, and the
validation/error paths. Every fixture and every output lands inside the
session-scoped temporary project tree, which is discarded wholesale after
the run, so the real project tree stays clean.

Run: pytest tests/test_captions.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from video_editor import project
from video_editor.media import probe as probe_mod
from video_editor.tools.captions import _check_color

FIXTURE_A = "___cap_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_C = "___cap_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"

# Outputs produced by the tests (inside the isolated output tree).
OUT_BASIC = "___cap_a_basic.mp4"
OUT_STYLED = "___cap_a_styled.mp4"
OUT_SPECIAL = "___cap_a_special.mp4"
OUT_CLAMPED = "___cap_a_clamped.mp4"
OUT_VIDEO_ONLY = "___cap_c_video.mp4"
OUT_OVERWRITE = "___cap_overwrite.mp4"
OUT_DURATION = "___cap_a_duration.mp4"
OUT_PRESET = "___cap_a_preset.mp4"
OUT_FADE_SLIDE = "___cap_a_fade_slide.mp4"
OUT_OPACITY = "___cap_a_opacity.mp4"


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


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


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def test_fixture_creation(clips) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), f"empty fixture files: {sizes}"


# ---------------------------------------------------------------------------
# add_captions — happy paths
# ---------------------------------------------------------------------------


def test_captions_basic(call, clips) -> None:
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "Hello world", "start": 0.2, "end": 1.0},
                {"text": "Second line", "start": 1.0, "end": 1.8},
            ],
            "output_name": OUT_BASIC,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_BASIC
    duration = payload.get("output_duration_seconds")
    assert payload["output"] == f"output/{OUT_BASIC}", payload
    assert payload["caption_count"] == 2, payload
    assert payload["output_size_bytes"] > 0, payload
    assert duration is not None, payload
    assert 1.8 <= duration <= 2.2, payload
    assert out_path.is_file(), f"missing output file: {out_path}"


def test_captions_custom_styles(call, clips) -> None:
    # Mixed styles in one render: georgia bold with a box on top, big golden
    # centered text with a wide outline, default-styled bottom caption.
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "Top box",
                    "start": 0.0,
                    "end": 0.7,
                    "font": "georgia bold",
                    "size": 32,
                    "box_color": "#00000080",
                    "align": "top",
                },
                {
                    "text": "BIG GOLD",
                    "start": 0.7,
                    "end": 1.4,
                    "size": 72,
                    "color": "#FFD700",
                    "outline_width": 5,
                    "outline_color": "0x101010",
                    "align": "center",
                },
                {
                    "text": "plain bottom",
                    "start": 1.4,
                    "end": 2.0,
                },
            ],
            "output_name": OUT_STYLED,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_STYLED
    duration = payload.get("output_duration_seconds")
    summary = probe_out(OUT_STYLED)
    assert payload["caption_count"] == 3, payload
    assert payload["output_size_bytes"] > 0, payload
    assert duration is not None, payload
    assert 1.8 <= duration <= 2.2, payload
    assert (summary.get("video") or [{}])[0].get("width") == 320, summary
    assert out_path.is_file(), f"missing output file: {out_path}"


def test_captions_special_characters(call, clips) -> None:
    # Quotes, colons, commas, unicode, percent, and a newline must survive
    # via textfile plumbing without breaking the filtergraph.
    text = "It's a test: 'quoted, commas' — 100% ✓\nsecond line"
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": text, "start": 0.1, "end": 1.9}],
            "output_name": OUT_SPECIAL,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_SPECIAL
    assert payload["caption_count"] == 1, payload
    assert payload["output_size_bytes"] > 0, payload
    assert out_path.is_file(), f"missing output file: {out_path}"


def test_captions_end_clamped(call, clips) -> None:
    # end past the duration clamps; the flag must be reported.
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "first", "start": 0.0, "end": 99.0},
            ],
            "output_name": OUT_CLAMPED,
        },
    )
    assert payload["end_clamped_to_duration"] is True, payload
    assert payload["output_size_bytes"] > 0, payload


def test_captions_video_only(call, clips) -> None:
    # No audio stream: -map 0:a:0? must not fail the render.
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_C_POSIX,
            "captions": [{"text": "silent clip", "start": 0.5, "end": 1.5}],
            "output_name": OUT_VIDEO_ONLY,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_VIDEO_ONLY
    assert payload["caption_count"] == 1, payload
    assert payload["output_size_bytes"] > 0, payload
    assert out_path.is_file(), f"missing output file: {out_path}"


# ---------------------------------------------------------------------------
# add_captions — validation errors
# ---------------------------------------------------------------------------


def test_captions_empty_list(call_error, clips) -> None:
    text = call_error("add_captions", {"input": FIXTURE_A_POSIX, "captions": []})
    assert "non-empty" in text, _first(text)


def test_captions_not_a_list(call_error, clips) -> None:
    text = call_error(
        "add_captions", {"input": FIXTURE_A_POSIX, "captions": "hello"}
    )
    assert "non-empty list" in text, _first(text)


def test_captions_item_not_object(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {"input": FIXTURE_A_POSIX, "captions": ["just a string"]},
    )
    assert "must be an object" in text, _first(text)


def test_captions_missing_text(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {"input": FIXTURE_A_POSIX, "captions": [{"start": 0.0, "end": 1.0}]},
    )
    assert "text must be" in text, _first(text)


def test_captions_missing_start(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {"input": FIXTURE_A_POSIX, "captions": [{"text": "hi", "end": 1.0}]},
    )
    assert "start" in text, _first(text)


def test_captions_end_before_start(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 1.5, "end": 0.5}],
        },
    )
    assert "must be greater than start" in text, _first(text)


def test_captions_start_beyond_duration(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "late", "start": 5.0, "end": 6.0}],
        },
    )
    assert "beyond the input duration" in text, _first(text)


def test_captions_negative_start(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": -1.0, "end": 1.0}],
        },
    )
    assert "must be >= 0" in text, _first(text)


def test_captions_unknown_field(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "colour": "red"}
            ],
        },
    )
    assert "unknown field" in text, _first(text)


def test_captions_effects_reserved(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "hi",
                    "start": 0.0,
                    "end": 1.0,
                    "effects": {"type": "blur"},
                }
            ],
        },
    )
    assert "reserved" in text and "not supported yet" in text, _first(text)


def test_captions_bad_font(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "font": "no_such_font_xyz"}
            ],
        },
    )
    assert "not found" in text, _first(text)


def test_captions_missing_font_file(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "font": "fonts/nope.ttf"}
            ],
        },
    )
    assert "font file not found" in text, _first(text)


def test_captions_bad_align(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "align": "middle"}
            ],
        },
    )
    assert "align must be one of" in text, _first(text)


def test_captions_bad_color(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "color": "not a color!"}
            ],
        },
    )
    assert "must be a color" in text, _first(text)


def test_short_color_codes_render(call, clips) -> None:
    """FFmpeg itself does not know the short form."""
    call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "hi", "start": 0.0, "end": 1.0, "color": "#FA0",
                    "outline_color": "#123", "box_color": "#0008",
                    "shadow": True, "shadow_color": "#abc",
                }
            ],
            "output_name": "___cap_short_colors.mp4",
        },
    )


@pytest.mark.parametrize(
    ("given", "used"),
    [("#FA0", "#FFAA00"), ("#FA08", "#FFAA0088"), ("#FFAA00", "#FFAA00"),
     ("0xFFAA0080", "0xFFAA0080"), (" white ", "white")],
)
def test_color_forms(given, used) -> None:
    assert _check_color(given, "color") == used


@pytest.mark.parametrize("color", ["#12", "#12345", "#1234567", "0xFFF", "0x1234567"])
def test_color_with_wrong_length(color) -> None:
    with pytest.raises(ToolError, match="must be a color"):
        _check_color(color, "color")


def test_captions_bad_size(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "size": 0}
            ],
        },
    )
    assert "must be between 1 and 1000" in text, _first(text)


def test_captions_bad_outline_width(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "outline_width": -1}
            ],
        },
    )
    assert "must be between 0 and 20" in text, _first(text)


# ---------------------------------------------------------------------------
# cross-cutting guards
# ---------------------------------------------------------------------------


def test_refuses_overwrite(call, call_error, clips) -> None:
    call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
            "output_name": OUT_OVERWRITE,
        },
    )
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "already exists" in text, _first(text)


def test_output_name_traversal(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
            "output_name": "sub/cap.mp4",
        },
    )
    assert "bare filename" in text, _first(text)


def test_missing_input(call_error) -> None:
    text = call_error(
        "add_captions",
        {
            "input": "input/footage/nope.mp4",
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
        },
    )
    assert text, "expected a non-empty error message for missing input"


# ---------------------------------------------------------------------------
# new options: positioning, shadow, box padding/scrim, bold/italic
# ---------------------------------------------------------------------------

OUT_POSITION = "___cap_position.mp4"
OUT_SHADOW = "___cap_shadow.mp4"
OUT_SCRIM = "___cap_scrim.mp4"
OUT_STYLED_FLAGS = "___cap_flags.mp4"


def test_captions_positioning(call, clips) -> None:
    # Left/top with margins and offsets, right/bottom, and a centered
    # caption shifted only by offsets (margins ignored when centered).
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "left top",
                    "start": 0.0,
                    "end": 0.7,
                    "halign": "left",
                    "align": "top",
                    "margin_x": 20,
                    "margin_y": 10,
                    "offset_x": 5,
                    "offset_y": -4,
                },
                {
                    "text": "right bottom",
                    "start": 0.7,
                    "end": 1.4,
                    "halign": "right",
                    "align": "bottom",
                    "margin_x": 30,
                    "margin_y": 12,
                },
                {
                    "text": "centered shift",
                    "start": 1.4,
                    "end": 2.0,
                    "offset_x": -15,
                    "offset_y": 8,
                },
            ],
            "output_name": OUT_POSITION,
        },
    )
    assert payload["caption_count"] == 3, payload
    assert payload["output_size_bytes"] > 0, payload
    assert (project.OUTPUT_DIR / OUT_POSITION).is_file()


def test_captions_shadow_and_box(call, clips) -> None:
    # Shadow (with blur halo) combined with a padded, semi-transparent box.
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "shadowed",
                    "start": 0.0,
                    "end": 1.0,
                    "shadow": True,
                    "shadow_color": "#000000",
                    "shadow_x": 3,
                    "shadow_y": -2,
                    "shadow_blur": 4,
                    "box_color": "#202020",
                    "box_opacity": 0.6,
                    "box_padding": 8,
                },
                {
                    "text": "plain shadow",
                    "start": 1.0,
                    "end": 2.0,
                    "shadow": True,
                },
            ],
            "output_name": OUT_SHADOW,
        },
    )
    assert payload["caption_count"] == 2, payload
    assert payload["output_size_bytes"] > 0, payload
    assert (project.OUTPUT_DIR / OUT_SHADOW).is_file()


def test_captions_scrim_only(call, clips) -> None:
    # box_opacity without box_color adds a semi-transparent black scrim.
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "scrim",
                    "start": 0.0,
                    "end": 2.0,
                    "box_opacity": 0.5,
                    "box_padding": 16,
                }
            ],
            "output_name": OUT_SCRIM,
        },
    )
    assert payload["caption_count"] == 1, payload
    assert payload["output_size_bytes"] > 0, payload
    assert (project.OUTPUT_DIR / OUT_SCRIM).is_file()


def test_captions_bold_italic_flags(call, clips) -> None:
    # Explicit flags plus a multi-line caption; "georgia bold" keeps its
    # name-based style while italic is requested via flag.
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "Bold line\nSecond line",
                    "start": 0.0,
                    "end": 1.0,
                    "font": "arial",
                    "bold": True,
                },
                {
                    "text": "Bold italic",
                    "start": 1.0,
                    "end": 2.0,
                    "font": "georgia bold",
                    "italic": True,
                },
            ],
            "output_name": OUT_STYLED_FLAGS,
        },
    )
    assert payload["caption_count"] == 2, payload
    assert payload["output_size_bytes"] > 0, payload
    assert (project.OUTPUT_DIR / OUT_STYLED_FLAGS).is_file()


def test_captions_bad_halign(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "halign": "middle"}
            ],
        },
    )
    assert "halign must be one of" in text, _first(text)


def test_captions_fractional_offset(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "offset_x": 1.5}
            ],
        },
    )
    assert "must be a whole number" in text, _first(text)


def test_captions_negative_margin(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "margin_y": -1}
            ],
        },
    )
    assert "must be between 0 and 1000" in text, _first(text)


def test_captions_bad_shadow(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "shadow_x": 51}
            ],
        },
    )
    assert "must be between -50 and 50" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "shadow_blur": 21}
            ],
        },
    )
    assert "must be between 0 and 20" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "shadow_color": "nope!"}
            ],
        },
    )
    assert "must be a color" in text, _first(text)


def test_captions_non_bool_bold(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "bold": 1}
            ],
        },
    )
    assert "must be a boolean" in text, _first(text)


def test_captions_bad_box_opacity(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "box_opacity": 1.5}
            ],
        },
    )
    assert "must be between 0 and 1" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "hi",
                    "start": 0.0,
                    "end": 1.0,
                    "box_color": "black",
                    "box_opacity": 0.5,
                }
            ],
        },
    )
    assert "hex" in text and "0x" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "box_padding": 101}
            ],
        },
    )
    assert "must be between 0 and 100" in text, _first(text)


def test_captions_duration_shorthand(call, clips) -> None:
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "By duration", "start": 0.2, "duration": 0.6},
                # start + duration runs past the 2 s input: end is clamped.
                {"text": "Clamped", "start": 1.5, "duration": 2.0},
            ],
            "output_name": OUT_DURATION,
        },
    )
    assert payload["caption_count"] == 2, payload
    assert payload.get("end_clamped_to_duration") is True, payload
    assert (project.OUTPUT_DIR / OUT_DURATION).is_file()


def test_captions_duration_errors(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "duration": 1.0}
            ],
        },
    )
    assert "not both" in text, _first(text)
    text = call_error(
        "add_captions",
        {"input": FIXTURE_A_POSIX, "captions": [{"text": "hi", "start": 0.0}]},
    )
    assert "needs either 'end' or 'duration'" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 0.0, "duration": 0}],
        },
    )
    assert "must be > 0" in text, _first(text)


def test_captions_presets(call, call_error, clips) -> None:
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                # Explicit fields override the preset's base styling.
                {
                    "text": "Lower third",
                    "start": 0.0,
                    "end": 1.0,
                    "preset": "lower_third",
                    "size": 30,
                },
                {"text": "Karaoke line", "start": 1.0, "end": 1.8, "preset": "karaoke"},
            ],
            "output_name": OUT_PRESET,
        },
    )
    assert payload["caption_count"] == 2, payload
    assert (project.OUTPUT_DIR / OUT_PRESET).is_file()
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "preset": "nope"}
            ],
        },
    )
    assert "preset must be one of" in text, _first(text)
    assert "lower_third" in text, _first(text)


def test_captions_fade_slide(call, clips) -> None:
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "Fade and slide",
                    "start": 0.0,
                    "end": 1.2,
                    "fade_in": 0.2,
                    "fade_out": 0.2,
                    "slide_in": 0.3,
                    "slide_out": 0.3,
                    "slide_distance": 40,
                },
                {
                    "text": "SHOUTED",
                    "start": 1.2,
                    "end": 1.9,
                    "text_transform": "upper",
                    "max_chars_per_line": 20,
                },
            ],
            "output_name": OUT_FADE_SLIDE,
        },
    )
    assert payload["caption_count"] == 2, payload
    assert (project.OUTPUT_DIR / OUT_FADE_SLIDE).is_file()


def test_captions_effect_timing_errors(call_error, clips) -> None:
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "fade_in": 2.0}
            ],
        },
    )
    assert "exceeds the caption duration" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "fade_out": -0.5}
            ],
        },
    )
    assert "must be >= 0" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "rotation": 181}
            ],
        },
    )
    assert "between -180 and 180" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "rotation": 5}
            ],
        },
    )
    assert "rotation is not supported" in text, _first(text)
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "slide_distance": 0}
            ],
        },
    )
    assert "must be between 1 and 500" in text, _first(text)


def test_captions_opacity(call, call_error, clips) -> None:
    payload = call(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {
                    "text": "Faded",
                    "start": 0.0,
                    "end": 1.0,
                    "color": "#FF0000",
                    "opacity": 0.5,
                }
            ],
            "output_name": OUT_OPACITY,
        },
    )
    assert payload["caption_count"] == 1, payload
    text = call_error(
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "opacity": 0.5}
            ],
        },
    )
    assert "hex" in text and "0x" in text, _first(text)


# ---------------------------------------------------------------------------
# unit tests for the filter builder (no FFmpeg, no Windows fonts needed)
# ---------------------------------------------------------------------------

from video_editor.tools import captions as _captions_mod  # noqa: E402


def _unit_caption(**overrides: Any) -> dict[str, Any]:
    caption: dict[str, Any] = {
        "text": "hi",
        "start": 0.0,
        "end": 1.0,
        "font": Path("C:/Windows/Fonts/arial.ttf"),
        "text_path": Path("caption_0.txt"),
        "size": 64,
        "color": "white",
        "outline_width": 3,
        "outline_color": "black",
        "box_color": None,
        "box_padding": 12,
        "align": "bottom",
        "halign": "center",
        "offset_x": 0,
        "offset_y": 0,
        "margin_x": 0,
        "margin_y": 0,
        "shadow": False,
        "shadow_color": "black",
        "shadow_x": 2,
        "shadow_y": 2,
        "shadow_blur": 0,
    }
    caption.update(overrides)
    return caption


def test_unit_default_filter_is_unchanged() -> None:
    (filter_text,) = _captions_mod._drawtext_filters(_unit_caption())
    assert "x='(w-text_w)/2'" in filter_text
    assert "y='h-text_h-h*0.06'" in filter_text
    assert "box=1" not in filter_text
    assert "shadowcolor" not in filter_text


def test_unit_positioning_expressions() -> None:
    assert (
        _captions_mod._x_expression("left", margin_x=20, offset_x=5)
        == "w*0.06+25"
    )
    assert (
        _captions_mod._x_expression("right", margin_x=30, offset_x=-5)
        == "w-text_w-w*0.06-35"
    )
    assert (
        _captions_mod._x_expression("center", margin_x=99, offset_x=-15)
        == "(w-text_w)/2-15"
    )
    assert (
        _captions_mod._y_expression("top", margin_y=10, offset_y=-4)
        == "h*0.06+6"
    )
    assert (
        _captions_mod._y_expression("bottom", margin_y=12, offset_y=0)
        == "h-text_h-h*0.06-12"
    )
    assert (
        _captions_mod._y_expression("center", margin_y=99, offset_y=8)
        == "(h-text_h)/2+8"
    )


def test_unit_shadow_and_box() -> None:
    filters = _captions_mod._drawtext_filters(
        _unit_caption(
            shadow=True,
            shadow_color="#000000",
            shadow_x=3,
            shadow_y=-2,
            shadow_blur=4,
            box_color="#20202099",
            box_padding=8,
        )
    )
    # Halo first (expanded offset, shadow sign-aware), then the main pass.
    assert len(filters) == 2
    assert "shadowx=7" in filters[0] and "shadowy=-6" in filters[0]
    assert "shadowx=3" in filters[1] and "shadowy=-2" in filters[1]
    assert "boxcolor='#20202099'" in filters[1]
    assert "boxborderw=8" in filters[1]
    # No halo without blur, but the shadow itself is still emitted.
    (only,) = _captions_mod._drawtext_filters(_unit_caption(shadow=True))
    assert "shadowx=2" in only and "shadowy=2" in only


def test_unit_apply_alpha() -> None:
    assert _captions_mod._apply_alpha("#202020", 0.5) == "#20202080"
    assert _captions_mod._apply_alpha("#F80", 0.5) == "#FF880080"
    assert _captions_mod._apply_alpha("#20202099", 1.0) == "#20202099"
    assert _captions_mod._apply_alpha("0x112233", 0.5) == "#11223380"
    assert _captions_mod._apply_alpha("black", 0.5) == "black"
    with pytest.raises(Exception):  # ToolError from the strict path
        _captions_mod._apply_alpha("black", 0.5, strict=True)


def test_unit_font_style_split() -> None:
    assert _captions_mod._split_font_style("georgia bold") == (
        "georgia",
        True,
        False,
    )
    assert _captions_mod._split_font_style("arial italic") == (
        "arial",
        False,
        True,
    )
    assert _captions_mod._split_font_style("arial black") == (
        "arial black",
        False,
        False,
    )


def test_windows_font_name_is_found_everywhere() -> None:
    regular = _captions_mod._resolve_font("arial", "font")
    bold = _captions_mod._resolve_font("arial", "font", bold=True)
    assert regular.is_file() and bold.is_file()
    assert bold != regular


@pytest.mark.skipif(shutil.which("fc-match") is None or os.name == "nt",
                    reason="needs fontconfig")
def test_fontconfig_lookup() -> None:
    families = subprocess.run(
        ["fc-list", ":scalable=true", "family"],
        capture_output=True, encoding="utf-8", check=True,
    ).stdout.splitlines()
    family = sorted(line.split(",")[0] for line in families if line)[0]
    family = family.replace("\\", "")
    assert _captions_mod._resolve_font(family, "font").is_file()
    assert _captions_mod._fontconfig_font(family, False, False) is not None
    # fc-match offers a substitute for anything; a wrong name must not use it.
    for name in ("no_such_font_xyz", "no such:family=arial", "-V"):
        assert _captions_mod._fontconfig_font(name, False, False) is None


def _parse_unit(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    """Parse one caption against a dummy font file (no FFmpeg needed)."""
    font_path = tmp_path / "dummy.ttf"
    font_path.write_bytes(b"not a real font")
    caption: dict[str, Any] = {
        "text": "Hello world",
        "start": 0.5,
        "duration": 1.0,
        "font": str(font_path),
    }
    caption.update(overrides)
    if "end" in overrides and "duration" not in overrides:
        caption.pop("duration", None)
    return _captions_mod._parse_captions([caption], 2.0)[0]


def test_unit_parse_duration_shorthand(tmp_path: Path) -> None:
    parsed = _parse_unit(tmp_path)
    assert parsed["start"] == 0.5
    assert parsed["end"] == 1.5
    with pytest.raises(Exception):  # ToolError: both end and duration
        _parse_unit(tmp_path, end=1.5, duration=1.0)
    with pytest.raises(Exception):  # ToolError: duration must be > 0
        _parse_unit(tmp_path, duration=0)


def test_unit_parse_preset_override(tmp_path: Path) -> None:
    parsed = _parse_unit(tmp_path, end=1.5, preset="lower_third")
    assert parsed["halign"] == "left"
    assert parsed["size"] == 48
    assert parsed["box_color"] == "#000000CC"
    assert parsed["bold"] is True
    overridden = _parse_unit(
        tmp_path, end=1.5, preset="lower_third", size=30, halign="right"
    )
    assert overridden["size"] == 30
    assert overridden["halign"] == "right"
    with pytest.raises(Exception):  # ToolError
        _parse_unit(tmp_path, end=1.5, preset="nope")


def test_unit_parse_opacity_bakes_alpha(tmp_path: Path) -> None:
    parsed = _parse_unit(tmp_path, end=1.5, color="#FF0000", opacity=0.5)
    assert parsed["color"] == "#FF000080"
    with pytest.raises(Exception):  # ToolError: named color cannot take alpha
        _parse_unit(tmp_path, end=1.5, opacity=0.5)


def test_unit_parse_text_transform_and_wrap(tmp_path: Path) -> None:
    assert _parse_unit(tmp_path, end=1.5, text_transform="upper")["text"] == "HELLO WORLD"
    assert _parse_unit(tmp_path, end=1.5, text="hello world", text_transform="title")["text"] == "Hello World"
    wrapped = _parse_unit(
        tmp_path, end=1.5, text="the quick brown fox", max_chars_per_line=10
    )
    assert wrapped["text"] == "the quick\nbrown fox"


def test_unit_wrap_text() -> None:
    assert _captions_mod._wrap_text("the quick brown fox", 10) == "the quick\nbrown fox"
    assert _captions_mod._wrap_text("supercalifragilistic", 8) == "supercal\nifragili\nstic"
    assert _captions_mod._wrap_text("  spaced   out  ", 20) == "spaced out"
    assert _captions_mod._wrap_text("short", 10) == "short"


def test_unit_fade_alpha_expression() -> None:
    caption = _unit_caption(start=0.0, end=1.0, fade_in=0.2)
    assert "alpha='if(lt(t,0.2),max(0,(t-0)/0.2),1)'" in _captions_mod._drawtext_filter(caption)
    caption = _unit_caption(start=0.0, end=1.0, fade_out=0.3)
    assert "alpha='if(gt(t,0.7),max(0,(1-t)/0.3),1)'" in _captions_mod._drawtext_filter(caption)
    caption = _unit_caption(start=0.0, end=1.0, fade_in=0.2, fade_out=0.3)
    assert "min(" in _captions_mod._drawtext_filter(caption)


def test_unit_slide() -> None:
    caption = _unit_caption(
        start=0.0, end=1.0, slide_in=0.25, slide_out=0.25, slide_distance=40
    )
    filter_text = _captions_mod._drawtext_filter(caption)
    assert "x='(w-text_w)/2-40+40*max(0,min(1,(t-0)/0.25))+40*max(0,min(1,(t-0.75)/0.25))'" in filter_text


def test_unit_parse_effect_defaults_and_validation(tmp_path: Path) -> None:
    parsed = _parse_unit(tmp_path, end=1.5)
    assert parsed["fade_in"] == 0.0
    assert parsed["slide_distance"] == 60
    assert parsed["rotation"] == 0.0
    with pytest.raises(Exception):  # ToolError: fade longer than the span
        _parse_unit(tmp_path, end=1.5, fade_in=2.0)
    with pytest.raises(Exception):  # ToolError: rotation out of range
        _parse_unit(tmp_path, end=1.5, rotation=181)


@pytest.mark.parametrize("text", ["one\ntwo", "one\r\ntwo", "one\rtwo"])
def test_line_breaks_are_single_characters(tmp_path, text) -> None:
    """drawtext renders a CRLF as a break plus an extra blank line."""
    path = tmp_path / "caption.txt"
    _captions_mod._write_text(path, text)
    assert path.read_bytes() == b"one\rtwo"
