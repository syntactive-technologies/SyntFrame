"""M4 editing-tool tests: fixture generation + in-process tool calls.

Creates three synthetic clips under input/footage/ (two compatible-parameter
pairs plus a video-only clip), then drives trim_video, concatenate_videos,
list_output_files and get_output_info through ``create_server()`` +
``MCPServer.call_tool`` (no transport needed). Every fixture and every output
produced by the run is removed on exit so the project tree stays clean.

Run: venv\\Scripts\\python.exe tests\\test_editing_tools.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mcp.server.mcpserver.exceptions import ToolError

from video_editor import asset_registry, project
from video_editor.media import ffmpeg as runner
from video_editor.media import probe as probe_mod
from video_editor.server import create_server

RESULTS: list[tuple[str, str, str]] = []

FIXTURE_A = "___edit_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_B = "___edit_b.mp4"  # 2 s, 640x480@10, 880 Hz sine (incompatible)
FIXTURE_C = "___edit_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_PATHS = {
    "a": project.FOOTAGE_DIR / FIXTURE_A,
    "b": project.FOOTAGE_DIR / FIXTURE_B,
    "c": project.FOOTAGE_DIR / FIXTURE_C,
}
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_B_POSIX = f"input/footage/{FIXTURE_B}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"

# Outputs produced by the run; removed on exit.
OUT_TRIM_DEFAULT = "___edit_a_trimmed.mp4"
OUT_TRIM_EXPLICIT = "___edit_trim_explicit.mp4"
OUT_TRIM_CHAIN = "___edit_a_trimmed_chain.mp4"
OUT_CONCAT_COPY = "___edit_concat_copy.mp4"
OUT_CONCAT_REENCODE = "___edit_concat_reencode.mp4"
OUT_CONCAT_SILENT = "___edit_concat_silent.mp4"
OUT_CONCAT_DEFAULT = "___edit_a_concat.mp4"
PRODUCED_OUTPUTS = [
    OUT_TRIM_DEFAULT,
    OUT_TRIM_EXPLICIT,
    OUT_TRIM_CHAIN,
    OUT_CONCAT_COPY,
    OUT_CONCAT_REENCODE,
    OUT_CONCAT_SILENT,
]


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def create_fixtures() -> None:
    """Generate the three fixture clips (A/B with audio, C video-only)."""
    project.ensure_project_dirs()
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
            str(FIXTURE_PATHS["a"]),
        ],
        timeout=120,
    )
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=640x480:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest",
            str(FIXTURE_PATHS["b"]),
        ],
        timeout=120,
    )
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
            "-an",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(FIXTURE_PATHS["c"]),
        ],
        timeout=120,
    )


def call(server, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Call *name* in-process and return its JSON payload."""
    result = asyncio.run(server.call_tool(name, args))
    if result.is_error:
        raise AssertionError(f"{name} reported an error: {result.content}")
    return json.loads(result.content[0].text)


def call_expect_error(server, name: str, args: dict[str, Any]) -> str:
    """Call *name* in-process, expecting an anticipated failure; return text."""
    try:
        result = asyncio.run(server.call_tool(name, args))
    except ToolError as exc:
        return str(exc)
    if getattr(result, "is_error", False):
        return "\n".join(
            item.text
            for item in result.content
            if getattr(item, "type", "") == "text"
        )
    raise AssertionError(f"{name} unexpectedly succeeded: {result}")


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def test_fixture_creation() -> None:
    try:
        create_fixtures()
    except runner.FFmpegError as exc:
        record("fixtures_created", False, f"{exc} {exc.stderr_tail or ''}")
        return
    sizes = {key: path.stat().st_size for key, path in FIXTURE_PATHS.items()}
    record(
        "fixtures_created",
        all(size > 0 for size in sizes.values()),
        json.dumps(sizes),
    )


# ---------------------------------------------------------------------------
# trim_video
# ---------------------------------------------------------------------------


def test_trim_default_name(server) -> None:
    payload = call(
        server,
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": 0.5, "end": 1.5},
    )
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["input"] == FIXTURE_A_POSIX
        and payload["output"] == f"output/{OUT_TRIM_DEFAULT}"
        and payload["requested_duration_seconds"] == 1.0
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 0.85 <= duration <= 1.15
    )
    record("trim_default_name", ok, json.dumps(payload))


def test_trim_explicit_name(server) -> None:
    payload = call(
        server,
        "trim_video",
        {
            "input": FIXTURE_B_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": OUT_TRIM_EXPLICIT,
        },
    )
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["output"] == f"output/{OUT_TRIM_EXPLICIT}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 0.85 <= duration <= 1.15
    )
    record("trim_explicit_name", ok, json.dumps(payload))


def test_trim_start_negative(server) -> None:
    text = call_expect_error(
        server,
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": -1.0, "end": 1.0},
    )
    record("trim_start_negative", "start must be >= 0" in text, _first(text))


def test_trim_end_not_after_start(server) -> None:
    text = call_expect_error(
        server,
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": 1.0, "end": 1.0},
    )
    record(
        "trim_end_not_after_start",
        "end must be greater than start" in text,
        _first(text),
    )


def test_trim_end_beyond_duration(server) -> None:
    text = call_expect_error(
        server,
        "trim_video",
        {"input": FIXTURE_A_POSIX, "start": 0.0, "end": 5.0},
    )
    record(
        "trim_end_beyond_duration",
        "beyond the input duration" in text,
        _first(text),
    )


def test_trim_missing_input(server) -> None:
    text = call_expect_error(
        server,
        "trim_video",
        {"input": "input/footage/no_such_clip.mp4", "start": 0.0, "end": 1.0},
    )
    record("trim_missing_input", "not an existing file" in text, _first(text))


def test_trim_chains_previous_render(server) -> None:
    # D-020: an earlier render under output/ is a valid input, so edits chain
    # together. test_trim_default_name produced OUT_TRIM_DEFAULT (a 1.0 s clip).
    payload = call(
        server,
        "trim_video",
        {
            "input": f"output/{OUT_TRIM_DEFAULT}",
            "start": 0.0,
            "end": 0.5,
            "output_name": OUT_TRIM_CHAIN,
        },
    )
    record(
        "trim_chains_previous_render",
        payload["output"] == f"output/{OUT_TRIM_CHAIN}"
        and payload.get("output_size_bytes", 0) > 0,
        json.dumps(payload),
    )


def test_trim_output_name_traversal(server) -> None:
    text = call_expect_error(
        server,
        "trim_video",
        {
            "input": FIXTURE_A_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": "../evil.mp4",
        },
    )
    record(
        "trim_output_name_traversal",
        "bare filename" in text,
        _first(text),
    )


def test_trim_refuses_overwrite(server) -> None:
    # Start from a clean slate: test_trim_explicit_name created this output.
    (project.OUTPUT_DIR / OUT_TRIM_EXPLICIT).unlink(missing_ok=True)
    call(
        server,
        "trim_video",
        {
            "input": FIXTURE_A_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": OUT_TRIM_EXPLICIT,
        },
    )
    text = call_expect_error(
        server,
        "trim_video",
        {
            "input": FIXTURE_A_POSIX,
            "start": 0.0,
            "end": 1.0,
            "output_name": OUT_TRIM_EXPLICIT,
        },
    )
    record("trim_refuses_overwrite", "already exists" in text, _first(text))


# ---------------------------------------------------------------------------
# concatenate_videos
# ---------------------------------------------------------------------------


def test_concat_copy(server) -> None:
    payload = call(
        server,
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX], "output_name": OUT_CONCAT_COPY},
    )
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["method"] == "copy"
        and payload["count"] == 2
        and payload["inputs"] == [FIXTURE_A_POSIX, FIXTURE_A_POSIX]
        and payload["output"] == f"output/{OUT_CONCAT_COPY}"
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 3.8 <= duration <= 4.2
    )
    record("concat_copy", ok, json.dumps(payload))


def test_concat_reencode(server) -> None:
    payload = call(
        server,
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_B_POSIX],
            "output_name": OUT_CONCAT_REENCODE,
        },
    )
    duration = payload.get("output_duration_seconds")
    ok = payload["method"] == "re-encode" and duration is not None and 3.8 <= duration <= 4.2
    record("concat_reencode", ok, json.dumps(payload))


def test_concat_no_audio_input(server) -> None:
    """A (with audio) + C (video only) must re-encode with silent audio."""
    payload = call(
        server,
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_C_POSIX], "output_name": OUT_CONCAT_SILENT},
    )
    out_path = project.OUTPUT_DIR / OUT_CONCAT_SILENT
    summary = probe_mod.probe_media(out_path)
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["method"] == "re-encode"
        and len(summary["audio"]) == 1
        and duration is not None
        and 3.8 <= duration <= 4.2
    )
    record("concat_no_audio_input", ok, json.dumps(payload))


def test_concat_default_name(server) -> None:
    payload = call(
        server,
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX]},
    )
    expected = f"output/{OUT_CONCAT_DEFAULT}"
    record(
        "concat_default_name",
        payload["output"] == expected and payload["method"] == "copy",
        json.dumps({"output": payload["output"], "method": payload["method"]}),
    )
    (project.OUTPUT_DIR / OUT_CONCAT_DEFAULT).unlink(missing_ok=True)


def test_concat_single_input(server) -> None:
    text = call_expect_error(
        server, "concatenate_videos", {"inputs": [FIXTURE_A_POSIX]}
    )
    record("concat_single_input", "at least 2 inputs" in text, _first(text))


def test_concat_missing_input(server) -> None:
    text = call_expect_error(
        server,
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, "input/footage/no_such_clip.mp4"]},
    )
    record("concat_missing_input", "not an existing file" in text, _first(text))


def test_concat_output_name_traversal(server) -> None:
    text = call_expect_error(
        server,
        "concatenate_videos",
        {
            "inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX],
            "output_name": "sub/concat.mp4",
        },
    )
    record(
        "concat_output_name_traversal",
        "bare filename" in text,
        _first(text),
    )


def test_concat_refuses_overwrite(server) -> None:
    # Start from a clean slate: test_concat_copy created this output.
    (project.OUTPUT_DIR / OUT_CONCAT_COPY).unlink(missing_ok=True)
    call(
        server,
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX], "output_name": OUT_CONCAT_COPY},
    )
    text = call_expect_error(
        server,
        "concatenate_videos",
        {"inputs": [FIXTURE_A_POSIX, FIXTURE_A_POSIX], "output_name": OUT_CONCAT_COPY},
    )
    record("concat_refuses_overwrite", "already exists" in text, _first(text))


# ---------------------------------------------------------------------------
# output tools
# ---------------------------------------------------------------------------


def test_list_output_files(server) -> None:
    payload = call(server, "list_output_files", {})
    paths = [item["path"] for item in payload["files"]]
    expected = sorted(f"output/{name}" for name in PRODUCED_OUTPUTS)
    ok = (
        payload["count"] == len(paths)
        and paths == sorted(paths)
        and all(path in paths for path in expected)
        and all(item["size_bytes"] > 0 for item in payload["files"])
    )
    record("list_output_files", ok, f"{payload['count']} files")


def test_get_output_info(server) -> None:
    payload = call(server, "get_output_info", {"name": OUT_TRIM_DEFAULT})
    video = payload.get("video") or []
    audio = payload.get("audio") or []
    ok = (
        payload["name"] == OUT_TRIM_DEFAULT
        and payload["path"] == f"output/{OUT_TRIM_DEFAULT}"
        and payload["size_bytes"] > 0
        and payload["format"]["container"] in ("mov,mp4,m4a,3gp,3g2,mj2", "mp4")
        and len(video) == 1
        and video[0]["codec"] == "h264"
        and len(audio) == 1
        and audio[0]["codec"] == "aac"
    )
    record("get_output_info", ok, json.dumps(payload["format"]))


def test_get_output_info_missing(server) -> None:
    text = call_expect_error(server, "get_output_info", {"name": "no_such_file.mp4"})
    record("get_output_info_missing", "not an existing file" in text, _first(text))


def test_get_output_info_traversal(server) -> None:
    text = call_expect_error(server, "get_output_info", {"name": "../secret.mp4"})
    record("get_output_info_traversal", "bare filename" in text, _first(text))


def main() -> int:
    project.ensure_project_dirs()
    server = create_server()
    # Isolate the registry so test renders don't pollute the real
    # .registry/assets.json (matches test_asset_registry's approach).
    tmp_dir = project.PROJECT_ROOT / ".registry-test"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True)
    orig_dir = asset_registry.REGISTRY_DIR
    orig_file = asset_registry.REGISTRY_FILE
    asset_registry.REGISTRY_DIR = tmp_dir
    asset_registry.REGISTRY_FILE = tmp_dir / "assets.json"
    try:
        test_fixture_creation()
        test_trim_default_name(server)
        test_trim_explicit_name(server)
        test_trim_start_negative(server)
        test_trim_end_not_after_start(server)
        test_trim_end_beyond_duration(server)
        test_trim_missing_input(server)
        test_trim_chains_previous_render(server)
        test_trim_output_name_traversal(server)
        test_trim_refuses_overwrite(server)
        test_concat_copy(server)
        test_concat_reencode(server)
        test_concat_no_audio_input(server)
        test_concat_default_name(server)
        test_concat_single_input(server)
        test_concat_missing_input(server)
        test_concat_output_name_traversal(server)
        test_concat_refuses_overwrite(server)
        test_list_output_files(server)
        test_get_output_info(server)
        test_get_output_info_missing(server)
        test_get_output_info_traversal(server)
    finally:
        asset_registry.REGISTRY_DIR = orig_dir
        asset_registry.REGISTRY_FILE = orig_file
        shutil.rmtree(tmp_dir, ignore_errors=True)
        for path in FIXTURE_PATHS.values():
            path.unlink(missing_ok=True)
        for name in PRODUCED_OUTPUTS:
            (project.OUTPUT_DIR / name).unlink(missing_ok=True)
        (project.OUTPUT_DIR / OUT_CONCAT_DEFAULT).unlink(missing_ok=True)
    failures = [item for item in RESULTS if item[1] != "PASS"]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
