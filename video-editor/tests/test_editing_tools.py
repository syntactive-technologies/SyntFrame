"""M4 editing-tool tests: fixture generation + in-process tool calls.

Renders three synthetic clips into the isolated project tree (two
compatible-parameter pairs plus a video-only clip), then drives trim_video,
concatenate_videos, list_output_files and get_output_info through the
in-process MCP server. Isolation and fixture generation come from the shared
conftest fixtures (``project_root``, ``media``, ``server``, ``call``,
``call_error``); every output lands in the session's temporary project tree
and is discarded with it.

Run: pytest tests/test_editing_tools.py
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from video_editor import project
from video_editor.media import probe as probe_mod
from video_editor.tools import runner

FIXTURE_A = "___edit_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_B = "___edit_b.mp4"  # 2 s, 640x480@10, 880 Hz sine (incompatible)
FIXTURE_C = "___edit_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_B_POSIX = f"input/footage/{FIXTURE_B}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"

# Outputs produced by the suite (they persist for the session in the isolated
# output dir; OUT_CONCAT_DEFAULT is cleaned up by its own test).
OUT_TRIM_DEFAULT = "___edit_a_trimmed.mp4"
OUT_TRIM_EXPLICIT = "___edit_trim_explicit.mp4"
OUT_TRIM_CHAIN = "___edit_a_trimmed_chain.mp4"
OUT_CONCAT_COPY = "___edit_concat_copy.mp4"
OUT_CONCAT_REENCODE = "___edit_concat_reencode.mp4"
OUT_CONCAT_SILENT = "___edit_concat_silent.mp4"
OUT_CONCAT_DEFAULT = "___edit_a_concat.mp4"
OUT_CONCAT_FIRST = "___edit_concat_first.mp4"
OUT_CONCAT_MAX = "___edit_concat_max.mp4"
OUT_CONCAT_FIT = "___edit_concat_fit.mp4"
PRODUCED_OUTPUTS = [
    OUT_TRIM_DEFAULT,
    OUT_TRIM_EXPLICIT,
    OUT_TRIM_CHAIN,
    OUT_CONCAT_COPY,
    OUT_CONCAT_REENCODE,
    OUT_CONCAT_SILENT,
    OUT_CONCAT_FIRST,
    OUT_CONCAT_MAX,
    OUT_CONCAT_FIT,
]


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the three fixture clips (A/B with audio, C video-only)."""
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
        "b": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=640x480:rate=10",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage",
            name=FIXTURE_B,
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


@pytest.fixture
def trimmed_default(call, clips) -> Path:
    """Ensure ``output/OUT_TRIM_DEFAULT`` exists for the dependent tests.

    ``test_trim_default_name`` normally produces it; rendering it on demand
    keeps ``test_trim_chains_previous_render`` and ``test_get_output_info``
    from depending on test execution order.
    """
    path = project.OUTPUT_DIR / OUT_TRIM_DEFAULT
    if not path.exists():
        call(
            "trim_video",
            {"input": FIXTURE_A_POSIX, "start": 0.5, "end": 1.5},
        )
    return path


def test_fixture_creation(clips: dict[str, Path]) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# ---------------------------------------------------------------------------
# trim_video
# ---------------------------------------------------------------------------


def test_trim_default_name(call, clips) -> None:
    payload = call(
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": 0.5, "end": 1.5},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_TRIM_DEFAULT}"
        and payload["requested_duration_seconds"] == 1.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 0.85 <= duration <= 1.15
    ), json.dumps(payload)


def test_trim_explicit_name(call, clips) -> None:
    payload = call(
        "trim_video",
        {
            "input": FIXTURE_B_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": OUT_TRIM_EXPLICIT,
        },
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["output"] == f"output/{OUT_TRIM_EXPLICIT}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 0.85 <= duration <= 1.15
    ), json.dumps(payload)


def test_trim_start_negative(call, call_error, clips) -> None:
    text = call_error(
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": -1.0, "end": 1.0},
    )
    assert "start must be >= 0" in text, _first(text)


def test_trim_end_not_after_start(call, call_error, clips) -> None:
    text = call_error(
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": 1.0, "end": 1.0},
    )
    assert "end must be greater than start" in text, _first(text)


def test_trim_end_beyond_duration(call, call_error, clips) -> None:
    text = call_error(
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": 0.0, "end": 5.0},
    )
    assert "beyond the input duration" in text, _first(text)


def test_trim_missing_input(call, call_error) -> None:
    text = call_error(
        "trim_video",
        {"input": "input/footage/no_such_clip.mp4", "start": 0.0, "end": 1.0},
    )
    assert "not an existing file" in text, _first(text)


def test_trim_chains_previous_render(call, trimmed_default) -> None:
    # D-020: an earlier render under output/ is a valid input, so edits chain
    # together. test_trim_default_name normally produced OUT_TRIM_DEFAULT (a
    # 1.0 s clip); the fixture guarantees it either way.
    payload = call(
        "trim_video",
        {
            "input": f"output/{OUT_TRIM_DEFAULT}",
            "start": 0.0,
            "end": 0.5,
            "output_name": OUT_TRIM_CHAIN,
        },
    )
    assert (
        payload["output"] == f"output/{OUT_TRIM_CHAIN}"
        and payload.get("output_size_bytes", 0) > 0
    ), json.dumps(payload)


def test_trim_output_name_traversal(call, call_error, clips) -> None:
    text = call_error(
        "trim_video",
        {
            "input": FIXTURE_A_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": "../evil.mp4",
        },
    )
    assert "bare filename" in text, _first(text)


def test_trim_refuses_overwrite(call, call_error, clips) -> None:
    # Start from a clean slate: test_trim_explicit_name created this output.
    (project.OUTPUT_DIR / OUT_TRIM_EXPLICIT).unlink(missing_ok=True)
    call(
        "trim_video",
        {
            "input": FIXTURE_A_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": OUT_TRIM_EXPLICIT,
        },
    )
    text = call_error(
        "trim_video",
        {
            "input": FIXTURE_A_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": OUT_TRIM_EXPLICIT,
        },
    )
    assert "already exists" in text, _first(text)


# ---------------------------------------------------------------------------
# concatenate_videos
# ---------------------------------------------------------------------------


def test_concat_copy(call, clips) -> None:
    payload = call(
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX], "output_name": OUT_CONCAT_COPY},
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "copy"
        and payload["count"] == 2
        and payload["inputs"] == [FIXTURE_A_POSIX, FIXTURE_A_POSIX]
        and payload["output"] == f"output/{OUT_CONCAT_COPY}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 3.8 <= duration <= 4.2
    ), json.dumps(payload)


def test_concat_reencode(call, clips) -> None:
    payload = call(
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_B_POSIX],
            "output_name": OUT_CONCAT_REENCODE,
        },
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "re-encode"
        and duration is not None
        and 3.8 <= duration <= 4.2
    ), json.dumps(payload)


def test_concat_no_audio_input(call, clips) -> None:
    """A (with audio) + C (video only) must re-encode with silent audio."""
    payload = call(
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_C_POSIX], "output_name": OUT_CONCAT_SILENT},
    )
    out_path = project.OUTPUT_DIR / OUT_CONCAT_SILENT
    summary = probe_mod.probe_media(out_path)
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "re-encode"
        and len(summary["audio"]) == 1
        and duration is not None
        and 3.8 <= duration <= 4.2
    ), json.dumps(payload)


def test_concat_default_name(call, clips) -> None:
    payload = call(
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX]},
    )
    expected = f"output/{OUT_CONCAT_DEFAULT}"
    assert (
        payload["output"] == expected and payload["method"] == "copy"
    ), json.dumps({"output": payload["output"], "method": payload["method"]})
    (project.OUTPUT_DIR / OUT_CONCAT_DEFAULT).unlink(missing_ok=True)


def test_concat_single_input(call, call_error, clips) -> None:
    text = call_error(
        "concatenate_videos", {"inputs": [FIXTURE_A_POSIX]}
    )
    assert "at least 2 inputs" in text, _first(text)


def test_concat_missing_input(call, call_error, clips) -> None:
    text = call_error(
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, "input/footage/no_such_clip.mp4"]},
    )
    assert "not an existing file" in text, _first(text)


def test_concat_output_name_traversal(call, call_error, clips) -> None:
    text = call_error(
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX],
            "output_name": "sub/concat.mp4",
        },
    )
    assert "bare filename" in text, _first(text)


def test_concat_refuses_overwrite(call, call_error, clips) -> None:
    # Start from a clean slate: test_concat_copy created this output.
    (project.OUTPUT_DIR / OUT_CONCAT_COPY).unlink(missing_ok=True)
    call(
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX], "output_name": OUT_CONCAT_COPY},
    )
    text = call_error(
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX], "output_name": OUT_CONCAT_COPY},
    )
    assert "already exists" in text, _first(text)


def _region_luma(video_path: Path, x: int, y: int, w: int = 32, h: int = 32,
                 seconds: float = 0.5) -> float:
    """Mean luma (YAVG) of a cropped region of *video_path* at *seconds*.

    Mirrors ``test_render_composite._mean_luma_at``: ``signalstats`` plus a
    relative ``metadata=print`` file. Black pad measures 0; ``testsrc``
    measures well above 20.
    """
    meta_name = f".tmp_luma_{os.getpid()}_{int(round(seconds * 10))}.txt"
    try:
        runner.run_ffmpeg(
            [
                "-hide_banner", "-loglevel", "error",
                "-ss", f"{seconds}",
                "-t", "1",
                "-i", str(video_path),
                "-vf", f"crop={w}:{h}:{x}:{y},signalstats,metadata=print:file="
                       + meta_name,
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
        raise AssertionError(f"no YAVG samples for {video_path} @ {seconds}s")
    return sum(values[:5]) / len(values[:5])


def _concat_geometry(payload: dict, out_name: str) -> dict:
    out = probe_mod.probe_media(project.OUTPUT_DIR / out_name)
    return out["video"][0]


def test_concat_geometry_first_is_default(call, clips) -> None:
    payload = call(
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_B_POSIX],
            "output_name": OUT_CONCAT_FIRST,
        },
    )
    video = _concat_geometry(payload, OUT_CONCAT_FIRST)
    assert (
        payload["method"] == "re-encode"
        and payload["geometry"] == "first"
        and video["width"] == 320
        and video["height"] == 240
    ), json.dumps(payload)


def test_concat_geometry_max(call, clips) -> None:
    payload = call(
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_B_POSIX],
            "output_name": OUT_CONCAT_MAX,
            "geometry": "max",
        },
    )
    video = _concat_geometry(payload, OUT_CONCAT_MAX)
    assert (
        payload["method"] == "re-encode"
        and payload["geometry"] == "max"
        and video["width"] == 640
        and video["height"] == 480
    ), json.dumps(payload)


def test_concat_geometry_fit_keeps_small_clip_native(call, clips) -> None:
    payload = call(
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_B_POSIX],
            "output_name": OUT_CONCAT_FIT,
            "geometry": "fit",
        },
    )
    out_path = project.OUTPUT_DIR / OUT_CONCAT_FIT
    video = _concat_geometry(payload, OUT_CONCAT_FIT)
    assert (
        payload["method"] == "re-encode"
        and payload["geometry"] == "fit"
        and video["width"] == 640
        and video["height"] == 480
    ), json.dumps(payload)
    # FIXTURE_A (320x240) sits unscaled, centered in the 640x480 canvas:
    # the corner is black pad and the clip's center shows testsrc.
    assert _region_luma(out_path, 0, 0) < 20, "corner should be black pad"
    assert _region_luma(out_path, 304, 224) > 20, "center should show the clip"


def test_concat_geometry_invalid(call, call_error, clips) -> None:
    text = call_error(
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_B_POSIX],
            "output_name": "___edit_concat_bad.mp4",
            "geometry": "stretch",
        },
    )
    assert "geometry must be" in text, _first(text)


# ---------------------------------------------------------------------------
# output tools
# ---------------------------------------------------------------------------


def test_list_output_files(call) -> None:
    # Depends on the outputs produced by the earlier tests in this file
    # (pytest runs them in definition order, mirroring the old script).
    payload = call("list_output_files", {})
    paths = [item["path"] for item in payload["files"]]
    expected = sorted(f"output/{name}" for name in PRODUCED_OUTPUTS)
    assert (
        payload["count"] == len(paths)
        and paths == sorted(paths)
        and all(path in paths for path in expected)
        and all(item["size_bytes"] > 0 for item in payload["files"])
    ), f"{payload['count']} files"


def test_get_output_info(call, trimmed_default) -> None:
    payload = call("get_output_info", {"name": OUT_TRIM_DEFAULT})
    video = payload.get("video") or []
    audio = payload.get("audio") or []
    assert (
        payload["name"] == OUT_TRIM_DEFAULT
        and payload["path"] == f"output/{OUT_TRIM_DEFAULT}"
        and payload["size_bytes"] > 0
        and payload["format"]["container"] in ("mov,mp4,m4a,3gp,3g2,mj2", "mp4")
        and len(video) == 1
        and video[0]["codec"] == "h264"
        and len(audio) == 1
        and audio[0]["codec"] == "aac"
    ), json.dumps(payload["format"])


def test_get_output_info_missing(call, call_error) -> None:
    text = call_error("get_output_info", {"name": "no_such_file.mp4"})
    assert "not an existing file" in text, _first(text)


def test_get_output_info_traversal(call, call_error) -> None:
    text = call_error("get_output_info", {"name": "../secret.mp4"})
    assert "bare filename" in text, _first(text)
