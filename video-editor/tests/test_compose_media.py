"""Media-composition tool tests: fixture generation + in-process tool calls.

Creates synthetic fixtures inside the session's isolated project tree (the
autouse ``project_root`` fixture in ``conftest.py``): footage clips with/
without audio, a looped background track, a short sound effect, and a still
image in the resource tree. Then drives compose_media through the shared
in-process ``server`` fixture (no transport needed): music mix/replace/start,
sound effects, full and embedded image overlays, a combined render, the
video-only-input path, default output naming, and the validation/error paths.
Every fixture and every output produced by the tests lands inside the private
temp tree, which is discarded when the session ends.

Run: pytest tests/test_compose_media.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod

# Footage fixtures
FIX_A = "___comp_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIX_C = "___comp_c.mp4"  # 2 s, 320x240@25, video only (no audio)
# Resource fixtures
FIX_BGM = "___comp_bgm.mp3"  # 5 s sine — longer than the video, must loop/trim
FIX_SFX = "___comp_sfx.mp3"  # 0.3 s beep
FIX_IMG = "___comp_overlay.png"  # 100x60 solid-blue still

FIX_A_POSIX = f"input/footage/{FIX_A}"
FIX_C_POSIX = f"input/footage/{FIX_C}"
FIX_BGM_POSIX = f"input/resources/audio/{FIX_BGM}"
FIX_SFX_POSIX = f"input/resources/audio/{FIX_SFX}"
FIX_IMG_POSIX = f"input/resources/images/{FIX_IMG}"

# Output names produced by the tests (all inside the isolated output tree).
OUT_MIX = "___comp_mix.mp4"
OUT_REPLACE = "___comp_replace.mp4"
OUT_START = "___comp_start.mp4"
OUT_START_IN_TRACK = "___comp_start_in_track.mp4"
OUT_SFX = "___comp_sfx.mp4"
OUT_EMBED = "___comp_embed.mp4"
OUT_FULL = "___comp_full.mp4"
OUT_ALL = "___comp_all.mp4"
OUT_VIDEO_ONLY = "___comp_videoonly.mp4"
OUT_DEFAULT = "___comp_a_composed.mp4"
OUT_OVERWRITE = "___comp_overwrite.mp4"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media: Any) -> dict[str, Path]:
    """Generate the footage clips and resource files used by the suite.

    Replaces the old ``create_fixtures()`` driver: the FFmpeg recipes are the
    same, but the ``media`` factory appends the output path itself, so every
    fixture lands inside the isolated tree. Generation is skipped when a
    target already exists, so the fixtures are encoded once per session and
    must be treated as read-only inputs.
    """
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
            name=FIX_A,
            timeout=120,
        ),
        "c": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage",
            name=FIX_C,
            timeout=120,
        ),
        "bgm": media.generate(
            [
                "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                "-c:a", "libmp3lame", "-q:a", "4",
            ],
            dest="audio",
            name=FIX_BGM,
            timeout=120,
        ),
        "sfx": media.generate(
            [
                "-f", "lavfi", "-i", "sine=frequency=880:duration=0.3",
                "-c:a", "libmp3lame", "-q:a", "4",
            ],
            dest="audio",
            name=FIX_SFX,
            timeout=120,
        ),
        "img": media.generate(
            [
                "-f", "lavfi", "-i", "color=c=0x3366cc:s=100x60",
                "-frames:v", "1",
            ],
            dest="images",
            name=FIX_IMG,
            timeout=120,
        ),
    }


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


def duration_ok(payload: dict[str, Any], low: float = 1.8, high: float = 2.2) -> bool:
    duration = payload.get("output_duration_seconds")
    return duration is not None and low <= duration <= high


def test_fixture_creation(clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# ---------------------------------------------------------------------------
# compose_media — happy paths
# ---------------------------------------------------------------------------


def test_music_mix(call, clips) -> None:
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_MIX,
        },
    )
    summary = probe_out(OUT_MIX)
    ok = (
        payload["output"] == f"output/{OUT_MIX}"
        and payload["music_mode"] == "mix"
        and payload["sound_effect_count"] == 0
        and payload["image_count"] == 0
        and duration_ok(payload)
        and (summary.get("audio") or []) != []
        and (project.OUTPUT_DIR / OUT_MIX).is_file()
    )
    assert ok, json.dumps(payload)


def test_music_replace(call, clips) -> None:
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "mode": "replace", "volume": 0.9},
            "output_name": OUT_REPLACE,
        },
    )
    summary = probe_out(OUT_REPLACE)
    ok = (
        payload["music_mode"] == "replace"
        and duration_ok(payload)
        and (summary.get("audio") or []) != []
        and (project.OUTPUT_DIR / OUT_REPLACE).is_file()
    )
    assert ok, json.dumps(payload)


def test_music_start_offset(call, clips) -> None:
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "start": 1.0, "volume": 0.8},
            "output_name": OUT_START,
        },
    )
    summary = probe_out(OUT_START)
    ok = (
        duration_ok(payload)
        and (summary.get("audio") or []) != []
        and (project.OUTPUT_DIR / OUT_START).is_file()
    )
    assert ok, json.dumps(payload)


def test_music_start_in_track(call, clips) -> None:
    # start_in_track seeks into the 5 s music track; 4.5 s is beyond the
    # 2 s video duration, which `start` would reject — the two starts are
    # independent. Combined with a timeline delay to exercise both.
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {
                "file": FIX_BGM_POSIX,
                "mode": "replace",
                "start": 0.5,
                "start_in_track": 4.5,
            },
            "output_name": OUT_START_IN_TRACK,
        },
    )
    summary = probe_out(OUT_START_IN_TRACK)
    ok = (
        duration_ok(payload)
        and (summary.get("audio") or []) != []
        and (project.OUTPUT_DIR / OUT_START_IN_TRACK).is_file()
    )
    assert ok, json.dumps(payload)


def test_start_in_track_beyond_track_duration(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "start_in_track": 5.0},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "beyond the music track duration" in text, _first(text)


def test_start_in_track_negative(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "start_in_track": -1.0},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "must be >= 0" in text, _first(text)


# def test_sound_effects(call, clips) -> None:
#     payload = call(
#         "compose_media",
#         {
#             "input": FIX_A_POSIX,
#             "sound_effects": [
#                 {"file": FIX_SFX_POSIX, "start": 0.3},
#                 {"file": FIX_SFX_POSIX, "start": 1.2, "volume": 0.5},
#             ],
#             "output_name": OUT_SFX,
#         },
#     )
#     summary = probe_out(OUT_SFX)
#     ok = (
#         payload["sound_effect_count"] == 2
#         and duration_ok(payload)
#         and (summary.get("audio") or []) != []
#         and (project.OUTPUT_DIR / OUT_SFX).is_file()
#     )
#     assert ok, json.dumps(payload)


def test_images_embed(call, clips) -> None:
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [
                {
                    "file": FIX_IMG_POSIX,
                    "start": 0.5,
                    "end": 1.5,
                    "mode": "embed",
                    "position": "bottom-left",
                    "width_pct": 40,
                }
            ],
            "output_name": OUT_EMBED,
        },
    )
    summary = probe_out(OUT_EMBED)
    ok = (
        payload["image_count"] == 1
        and duration_ok(payload)
        and (summary.get("video") or [{}])[0].get("width") == 320
        and (project.OUTPUT_DIR / OUT_EMBED).is_file()
    )
    assert ok, json.dumps(payload)


def test_images_full(call, clips) -> None:
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 0.2, "end": 1.8, "mode": "full"}],
            "output_name": OUT_FULL,
        },
    )
    summary = probe_out(OUT_FULL)
    ok = (
        payload["image_count"] == 1
        and duration_ok(payload)
        and (project.OUTPUT_DIR / OUT_FULL).is_file()
    )
    assert ok, json.dumps(payload)


def test_all_sections_combined(call, clips) -> None:
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "mode": "mix", "volume": 0.4},
            "sound_effects": [{"file": FIX_SFX_POSIX, "start": 0.4}],
            "images": [
                {"file": FIX_IMG_POSIX, "start": 0.0, "end": 1.0, "mode": "full"},
                {
                    "file": FIX_IMG_POSIX,
                    "start": 1.0,
                    "mode": "embed",
                    "position": "center",
                    "width_pct": 25,
                },
            ],
            "output_name": OUT_ALL,
        },
    )
    summary = probe_out(OUT_ALL)
    ok = (
        payload["music_mode"] == "mix"
        and payload["sound_effect_count"] == 1
        and payload["image_count"] == 2
        and duration_ok(payload)
        and (summary.get("audio") or []) != []
        and (project.OUTPUT_DIR / OUT_ALL).is_file()
    )
    assert ok, json.dumps(payload)


def test_video_only_input(call, clips) -> None:
    # Fixture C has no audio track; mix mode must still produce output whose
    # audio comes entirely from the (looped) background track.
    payload = call(
        "compose_media",
        {
            "input": FIX_C_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_VIDEO_ONLY,
        },
    )
    summary = probe_out(OUT_VIDEO_ONLY)
    ok = (
        payload["music_mode"] == "mix"
        and duration_ok(payload)
        and (summary.get("audio") or []) != []
        and (project.OUTPUT_DIR / OUT_VIDEO_ONLY).is_file()
    )
    assert ok, json.dumps(payload)


def test_default_output_name(call, clips) -> None:
    payload = call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
        },
    )
    ok = (
        payload["output"] == f"output/{OUT_DEFAULT}"
        and (project.OUTPUT_DIR / OUT_DEFAULT).is_file()
    )
    assert ok, json.dumps(payload)


# ---------------------------------------------------------------------------
# compose_media — validation and error paths
# ---------------------------------------------------------------------------


def test_no_sections(call_error, clips) -> None:
    text = call_error("compose_media", {"input": FIX_A_POSIX})
    assert "nothing to compose" in text, _first(text)


def test_missing_music_file(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": "input/resources/audio/___comp_missing.mp3"},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "not found" in text.lower() or "missing" in text.lower(), _first(text)


def test_music_file_without_audio_stream(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_IMG_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "no audio stream" in text, _first(text)


def test_image_file_without_video_stream(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_BGM_POSIX, "start": 0.0}],
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "no video/image stream" in text, _first(text)


def test_bad_music_mode(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "mode": "overlay"},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "music.mode" in text, _first(text)


def test_full_mode_rejects_position(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 0.0, "mode": "full", "position": "center"}],
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "'embed' mode" in text, _first(text)


def test_start_beyond_duration(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "start": 5.0},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "beyond the input duration" in text, _first(text)


def test_end_before_start(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 1.0, "end": 0.5}],
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "greater than start" in text, _first(text)


def test_bad_volume(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "volume": 5},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "between 0 and 2" in text, _first(text)


def test_unknown_field(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "loop": True},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "unknown field" in text, _first(text)


def test_bad_width_pct(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 0.0, "width_pct": 200}],
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "width_pct" in text, _first(text)


def test_bad_position(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 0.0, "position": "middle"}],
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "images[0].position" in text, _first(text)


def test_refuses_overwrite(call, call_error, clips) -> None:
    call(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert "exists" in text.lower(), _first(text)


def test_output_name_traversal(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": "../___comp_evil.mp4",
        },
    )
    assert "output" in text.lower(), _first(text)


def test_resource_path_traversal(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": "input/resources/audio/../../footage/___comp_a.mp4"},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert text.strip() != "", f"expected a non-empty error message, got: {text!r}"


def test_missing_input(call_error, clips) -> None:
    text = call_error(
        "compose_media",
        {
            "input": "input/footage/___comp_nonexistent.mp4",
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    assert text.strip() != "", f"expected a non-empty error message, got: {text!r}"