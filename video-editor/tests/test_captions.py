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

from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod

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