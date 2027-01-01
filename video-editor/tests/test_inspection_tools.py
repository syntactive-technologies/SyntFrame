"""M3 inspection-tool tests: fixture generation + in-process tool calls.

Creates one small synthetic clip under input/footage/ (inside the isolated
project tree set up by conftest.py), then drives the tools through the
in-process server via the shared ``call``/``call_error`` fixtures.

Run: pytest tests/test_inspection_tools.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from video_editor import __version__, project

FIXTURE_NAME = "___test_fixture.mp4"
FIXTURE_POSIX = f"input/footage/{FIXTURE_NAME}"


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the synthetic clip once per session into the isolated tree.

    Replaces the old ``create_fixture()`` + ``finally: FIXTURE_PATH.unlink()``
    pair: the media factory writes into the conftest-patched footage dir and
    the temporary tree is discarded when the session ends.
    """
    path = media.generate(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
        ],
        dest="footage",
        name=FIXTURE_NAME,
        timeout=120.0,
    )
    return {"fixture": path}


def test_fixture_creation(clips) -> None:
    path = clips["fixture"]
    assert path.is_file(), f"fixture was not created: {path}"
    size = path.stat().st_size
    assert size > 0, f"fixture is empty: {path} ({size} bytes)"


def test_list_all(call, clips) -> None:
    payload = call("list_input_files", {})
    paths = [item["path"] for item in payload["files"]]
    assert payload["category"] == "all", payload["category"]
    assert payload["count"] == len(paths), payload["count"]
    assert paths == sorted(paths), paths
    fixture_entry = next(
        (item for item in payload["files"] if item["path"] == FIXTURE_POSIX), None
    )
    assert fixture_entry is not None, f"{FIXTURE_POSIX} not listed"
    assert fixture_entry["extension"] == ".mp4", fixture_entry
    assert fixture_entry["size_bytes"] > 0, fixture_entry


def test_list_category(call, clips) -> None:
    payload = call("list_input_files", {"category": "footage"})
    paths = [item["path"] for item in payload["files"]]
    assert payload["category"] == "footage", payload["category"]
    assert all(p.startswith("input/footage/") for p in paths), paths
    assert FIXTURE_POSIX in paths, paths

    payload = call("list_input_files", {"category": "images"})
    assert payload["category"] == "images", payload["category"]
    assert all(
        item["path"].startswith("input/resources/images/")
        for item in payload["files"]
    ), payload["files"]


def test_list_bad_category(call_error) -> None:
    text = call_error("list_input_files", {"category": "videos"})
    assert "unknown category" in text, text


def test_media_info(call, clips) -> None:
    payload = call("get_media_info", {"path": FIXTURE_POSIX})
    fmt = payload["format"]
    video = payload["video"][0] if payload["video"] else {}
    audio = payload["audio"][0] if payload["audio"] else {}
    duration = fmt.get("duration_seconds")
    assert payload["path"] == FIXTURE_POSIX, payload["path"]
    assert payload["size_bytes"] > 0, payload["size_bytes"]
    assert duration is not None, f"no duration in {fmt}"
    assert 1.8 <= duration <= 2.3, duration
    assert video.get("codec") == "h264", video
    assert video.get("width") == 320, video
    assert video.get("height") == 240, video
    assert video.get("fps") == 25.0, video
    assert audio.get("codec") == "aac", audio
    assert (audio.get("sample_rate_hz") or 0) > 0, audio


def test_media_info_traversal(call_error) -> None:
    text = call_error("get_media_info", {"path": "../secrets.mp4"})
    assert "escapes" in text, text

    text = call_error("get_media_info", {"path": "README.md"})
    assert "must live inside" in text, text


def test_media_info_missing(call_error) -> None:
    text = call_error(
        "get_media_info", {"path": "input/footage/no_such_file.mp4"}
    )
    assert "not an existing file" in text, text


def test_project_status(call, clips) -> None:
    payload = call("get_project_status", {})
    toolchain = payload["toolchain"]
    inputs = payload["inputs"]
    assert payload["server"]["name"] == "video-editor", payload["server"]
    assert payload["server"]["version"] == __version__, payload["server"]
    assert payload["project_root"] == str(project.PROJECT_ROOT), payload["project_root"]
    assert all(payload["directories"].values()), payload["directories"]
    assert toolchain["status"] == "ok", toolchain
    assert toolchain["ffmpeg"].startswith("ffmpeg version"), toolchain
    assert toolchain["ffprobe"].startswith("ffprobe version"), toolchain
    assert inputs["footage"] >= 1, inputs
    assert isinstance(payload["outputs"], list), payload["outputs"]
    assert bool(payload["generated_at"]), payload["generated_at"]