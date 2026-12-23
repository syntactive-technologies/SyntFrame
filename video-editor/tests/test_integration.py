"""M5.3 integration tests: the full end-to-end editing chain, plus negatives.

This module is the milestone-level acceptance pass (M5 checklist):

1. two synthetic clips are generated once per session (``chain_clips``);
2. ``trim_video`` cuts a 1.0 s segment out of each clip — renders chain from
   ``input/footage/`` into ``output/`` (D-020);
3. ``concatenate_videos`` joins the two trims. Their parameters match, so the
   join must be a stream copy (D-013); the joined file is verified with
   ffprobe through ``get_output_info`` (duration, video/audio streams). A
   second concat mixes geometries: D-013 requires a normalizing re-encode
   instead of a failure, so that case is asserted as a happy path with
   ``method == "re-encode"``;
4. a timeline project consumes the same chain — ``create_timeline_project``
   -> ``add_timeline_clip`` x2 (the trimmed renders under ``output/`` are
   valid clip sources, D-020) -> ``build_timeline``; the rendered build is
   verified with ffprobe (duration ~2.0 s, one h264 video + one aac audio
   stream) and the project document is checked for the recorded build;
5. ``get_project_status`` does a full pass over the session's project tree
   (server identity, directories, toolchain, input counts, output inventory).

Negative tests (D-011: anticipated failures surface as ``is_error`` results
carrying actionable ``ToolError`` messages, never raw FFmpeg dumps):

* path traversal outside the project root (D-005);
* missing input file;
* bad trim ranges (``end`` beyond the input duration);
* overwrite refusal (D-003: ``output/`` files are never overwritten);
* fewer than two concat inputs;
* a multi-video-stream input rejected by ``concatenate_videos``.

The module is one sequential lifecycle: tests run in definition order and
share the ``___int_`` fixtures/outputs. Do not randomize or parallelize.

Run: pytest tests/test_integration.py
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from video_editor import project

# ---------------------------------------------------------------------------
# fixtures and produced files (unique prefix so the module never collides
# with the ___edit_/___tl_ fixtures of the other test modules)
# ---------------------------------------------------------------------------

PROJECT_NAME = "___int_proj"

FIXTURE_A = "___int_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio + video)
FIXTURE_B = "___int_b.mp4"  # 2 s, 320x240@25, 880 Hz sine (compatible with A)
FIXTURE_C = "___int_c.mp4"  # 2 s, 640x480@10, 880 Hz sine (incompatible)
FIXTURE_MULTI = "___int_multi.mp4"  # two video streams — negative only

A_POSIX = f"input/footage/{FIXTURE_A}"
B_POSIX = f"input/footage/{FIXTURE_B}"
C_POSIX = f"input/footage/{FIXTURE_C}"
MULTI_POSIX = f"input/footage/{FIXTURE_MULTI}"

OUT_TRIM_A = "___int_trim_a.mp4"
OUT_TRIM_B = "___int_trim_b.mp4"
OUT_TRIM_C = "___int_trim_c.mp4"
OUT_TRIM_OVERWRITE = "___int_overwrite.mp4"
OUT_CONCAT = "___int_concat.mp4"
OUT_CONCAT_MIXED = "___int_concat_mixed.mp4"
OUT_BUILD = f"{PROJECT_NAME}_timeline.mp4"  # build_timeline default name

TRIM_A_POSIX = f"output/{OUT_TRIM_A}"
TRIM_B_POSIX = f"output/{OUT_TRIM_B}"
TRIM_C_POSIX = f"output/{OUT_TRIM_C}"

# Every output this module must have produced by the time the final
# get_project_status test runs.
PRODUCED_OUTPUTS = (
    OUT_TRIM_A,
    OUT_TRIM_B,
    OUT_TRIM_C,
    OUT_TRIM_OVERWRITE,
    OUT_CONCAT,
    OUT_CONCAT_MIXED,
    OUT_BUILD,
)


def _first(text: str) -> str:
    """Truncate error text for assertion messages."""
    return text[:140]


def _av_args(frequency: int, size: str, rate: int) -> list[str]:
    """ lavfi recipe: a 2 s testsrc clip plus a sine tone, H.264 + AAC. """
    return [
        "-f", "lavfi", "-i", f"testsrc=duration=2:size={size}:rate={rate}",
        "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest",
    ]


@pytest.fixture(scope="session")
def chain_clips(media) -> dict[str, Path]:
    """Generate the chain fixtures once per session (D-005: writes only
    under input/footage/; generation is skipped when a target exists)."""
    return {
        "a": media.generate(
            _av_args(440, "320x240", 25), dest="footage", name=FIXTURE_A, timeout=120
        ),
        "b": media.generate(
            _av_args(880, "320x240", 25), dest="footage", name=FIXTURE_B, timeout=120
        ),
        "c": media.generate(
            _av_args(880, "640x480", 10), dest="footage", name=FIXTURE_C, timeout=120
        ),
        # Two video streams in one file: the negative case for
        # concatenate_videos (which requires exactly one video stream each).
        "multi": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-map", "0:v", "-map", "1:v",
            ],
            dest="footage",
            name=FIXTURE_MULTI,
            timeout=120,
        ),
    }


def test_fixture_creation(chain_clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in chain_clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# ---------------------------------------------------------------------------
# the chain: trim -> concatenate -> verify
# ---------------------------------------------------------------------------


def test_trim_a(call, chain_clips) -> None:
    payload = call(
        "trim_video",
        {"input": A_POSIX, "start": 0.5, "end": 1.5, "output_name": OUT_TRIM_A},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["input"] == A_POSIX
        and payload["output"] == f"output/{OUT_TRIM_A}"
        and payload["requested_duration_seconds"] == 1.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 0.85 <= duration <= 1.15
    ), json.dumps(payload)


def test_trim_b(call, chain_clips) -> None:
    payload = call(
        "trim_video",
        {"input": B_POSIX, "start": 0.5, "end": 1.5, "output_name": OUT_TRIM_B},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_TRIM_B}"
        and payload["requested_duration_seconds"] == 1.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 0.85 <= duration <= 1.15
    ), json.dumps(payload)


def test_trim_c(call, chain_clips) -> None:
    # Different geometry/frame rate from A/B: used for the mixed concat below.
    payload = call(
        "trim_video",
        {"input": C_POSIX, "start": 0.0, "end": 1.0, "output_name": OUT_TRIM_C},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_TRIM_C}"
        and payload["requested_duration_seconds"] == 1.0
        and duration is not None
        and 0.85 <= duration <= 1.15
    ), json.dumps(payload)


def test_concat_compatible_is_copy(call, chain_clips) -> None:
    # D-013: identical parameters -> stream copy via the concat demuxer.
    payload = call(
        "concatenate_videos",
        {"inputs": [TRIM_A_POSIX, TRIM_B_POSIX], "output_name": OUT_CONCAT},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "copy"
        and payload["count"] == 2
        and payload["inputs"] == [TRIM_A_POSIX, TRIM_B_POSIX]
        and payload["output"] == f"output/{OUT_CONCAT}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.85 <= duration <= 2.15
    ), json.dumps(payload)


def test_concat_output_probe(call) -> None:
    # Verify the joined file with ffprobe (through get_output_info): one
    # h264 video stream at the source geometry, one aac audio stream, ~2.0 s.
    payload = call("get_output_info", {"name": OUT_CONCAT})
    video = payload.get("video") or []
    audio = payload.get("audio") or []
    duration = payload["format"].get("duration_seconds")
    fps = video[0].get("fps") if video else None
    assert (
        payload["name"] == OUT_CONCAT
        and payload["path"] == f"output/{OUT_CONCAT}"
        and payload["size_bytes"] > 0
        and len(video) == 1
        and video[0]["codec"] == "h264"
        and video[0]["width"] == 320
        and video[0]["height"] == 240
        and fps is not None
        and abs(fps - 25) < 0.5
        and len(audio) == 1
        and audio[0]["codec"] == "aac"
        and duration is not None
        and 1.85 <= duration <= 2.15
    ), json.dumps(payload)


def test_concat_mixed_is_reencode(call, chain_clips) -> None:
    # D-013: incompatible parameters (640x480@10 vs 320x240@25) are NOT a
    # failure — the join normalizes to the first input's geometry instead.
    payload = call(
        "concatenate_videos",
        {"inputs": [TRIM_A_POSIX, TRIM_C_POSIX], "output_name": OUT_CONCAT_MIXED},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "re-encode"
        and payload["count"] == 2
        and payload["output"] == f"output/{OUT_CONCAT_MIXED}"
        and duration is not None
        and 1.85 <= duration <= 2.15
    ), json.dumps(payload)

    info = call("get_output_info", {"name": OUT_CONCAT_MIXED})
    video = info.get("video") or []
    assert (
        len(video) == 1
        and video[0]["codec"] == "h264"
        and video[0]["width"] == 320  # normalized to the first input
        and video[0]["height"] == 240
    ), json.dumps(info)


def test_concat_needs_two_inputs(call_error) -> None:
    text = call_error("concatenate_videos", {"inputs": [A_POSIX]})
    assert "needs at least 2 inputs" in text, _first(text)


def test_concat_rejects_multi_video_stream(call_error, chain_clips) -> None:
    text = call_error(
        "concatenate_videos", {"inputs": [MULTI_POSIX, A_POSIX]}
    )
    assert "exactly one video stream" in text, _first(text)


# ---------------------------------------------------------------------------
# negatives: path safety (D-005), missing files, bad ranges, overwrite (D-003)
# ---------------------------------------------------------------------------


def test_trim_rejects_traversal(call_error) -> None:
    text = call_error(
        "trim_video",
        {"input": "../outside.mp4", "start": 0.0, "end": 1.0},
    )
    assert "escapes" in text, _first(text)


def test_trim_missing_input(call_error) -> None:
    text = call_error(
        "trim_video",
        {"input": "input/footage/___int_no_such_clip.mp4", "start": 0.0, "end": 1.0},
    )
    assert "not an existing file" in text, _first(text)


def test_trim_end_beyond_duration(call_error, chain_clips) -> None:
    text = call_error(
        "trim_video", {"input": A_POSIX, "start": 0.0, "end": 99.0}
    )
    assert "beyond the input duration" in text, _first(text)


def test_trim_refuses_overwrite(call, call_error, chain_clips) -> None:
    # D-003: the first trim creates the file; the second must fail instead of
    # overwriting it.
    call(
        "trim_video",
        {
            "input": A_POSIX,
            "start": 0.5,
            "end": 1.0,
            "output_name": OUT_TRIM_OVERWRITE,
        },
    )
    text = call_error(
        "trim_video",
        {
            "input": A_POSIX,
            "start": 0.5,
            "end": 1.0,
            "output_name": OUT_TRIM_OVERWRITE,
        },
    )
    assert "already exists" in text, _first(text)


# ---------------------------------------------------------------------------
# the timeline build over the same chain
# ---------------------------------------------------------------------------


def test_timeline_create(call) -> None:
    payload = call("create_timeline_project", {"name": PROJECT_NAME})
    assert (
        payload["project"] == PROJECT_NAME
        and payload["project_file"] == f"projects/{PROJECT_NAME}.json"
        and isinstance(payload["tracks"], list)
        and payload["tracks"]
    ), json.dumps(payload)


def test_timeline_add_chain_clips(call) -> None:
    # D-020: the trimmed renders under output/ are valid timeline sources.
    payload = call(
        "add_timeline_clip", {"name": PROJECT_NAME, "path": TRIM_A_POSIX}
    )
    clip = payload["clip"]
    assert (
        payload["project"] == PROJECT_NAME
        and payload["clip_count"] == 1
        and clip["id"].startswith("clip_")
        and clip["path"] == TRIM_A_POSIX
        and clip["track"] == "track_1"
    ), json.dumps(payload)

    payload = call(
        "add_timeline_clip", {"name": PROJECT_NAME, "path": TRIM_B_POSIX}
    )
    assert (
        payload["clip_count"] == 2
        and payload["clip"]["id"] != clip["id"]
        and payload["clip"]["track"] == "track_1"
    ), json.dumps(payload)


def test_timeline_build(call) -> None:
    data = call("get_timeline_project", {"name": PROJECT_NAME})
    clip_ids = [entry["id"] for entry in data["clips"]]
    assert len(clip_ids) == 2, json.dumps(data)

    payload = call("build_timeline", {"name": PROJECT_NAME, "clip_ids": clip_ids})
    duration = payload.get("output_duration_seconds")
    assert (
        payload["project"] == PROJECT_NAME
        and payload["method"] == "copy"  # both trims share parameters (D-013)
        and payload["clip_ids"] == clip_ids
        and len(payload["clips"]) == 2
        and payload["output"] == f"output/{OUT_BUILD}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.85 <= duration <= 2.15
        and "build_warning" not in payload  # the build was recorded
    ), json.dumps(payload)

    # Verify the rendered project file with ffprobe.
    info = call("get_output_info", {"name": OUT_BUILD})
    video = info.get("video") or []
    audio = info.get("audio") or []
    fps = video[0].get("fps") if video else None
    assert (
        len(video) == 1
        and video[0]["codec"] == "h264"
        and video[0]["width"] == 320
        and video[0]["height"] == 240
        and fps is not None
        and abs(fps - 25) < 0.5
        and len(audio) == 1
        and audio[0]["codec"] == "aac"
        and 1.85 <= info["format"]["duration_seconds"] <= 2.15
    ), json.dumps(info)

    # The project document records the build.
    data = call("get_timeline_project", {"name": PROJECT_NAME})
    assert len(data["builds"]) == 1, json.dumps(data)


# ---------------------------------------------------------------------------
# full pass over the session's project state
# ---------------------------------------------------------------------------


def test_project_status_full_pass(call) -> None:
    payload = call("get_project_status", {})

    assert payload["server"]["name"] and payload["server"]["version"], payload
    assert payload["project_root"] == str(project.PROJECT_ROOT), payload

    directories = payload["directories"]
    assert directories.get("input/footage") is True, directories
    assert directories.get("output") is True, directories
    assert all(directories.values()), directories  # every PROJECT_DIRS entry

    toolchain = payload["toolchain"]
    assert (
        toolchain["status"] == "ok"
        and toolchain["ffmpeg"]
        and toolchain["ffprobe"]
    ), toolchain

    inputs = payload["inputs"]
    assert inputs["footage"] >= 4 and inputs["total"] >= 4, inputs

    outputs = payload["outputs"]
    paths = {item["path"] for item in outputs}
    produced = {f"output/{name}" for name in PRODUCED_OUTPUTS}
    assert (
        len(outputs) == len(paths)  # one entry per unique output path
        and produced <= paths
        and all(item["size_bytes"] > 0 for item in outputs)
    ), json.dumps(sorted(paths))

    datetime.fromisoformat(payload["generated_at"])  # raises if malformed
