"""M5.1 timeline tests: fixture generation + in-process tool calls.

Creates synthetic clips under input/footage/ (two compatible-parameter clips,
a video-only clip, and an audio-only file that must be rejected as a clip),
then drives the six timeline tools through ``create_server()`` +
``MCPServer.call_tool`` (no transport needed). Every fixture, project
document, and output produced by the run is removed on exit so the project
tree stays clean.

Run: venv\\Scripts\\python.exe tests\\test_timeline.py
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

from video_editor import asset_registry, project, timeline
from video_editor.media import ffmpeg as runner
from video_editor.media import probe as probe_mod
from video_editor.server import create_server

RESULTS: list[tuple[str, str, str]] = []

PROJECT_NAME = "___tl_proj"

FIXTURE_A = "___tl_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_B = "___tl_b.mp4"  # 2 s, 640x480@10, 880 Hz sine (incompatible)
FIXTURE_C = "___tl_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_D = "___tl_d.mp3"  # 2 s audio only — must be rejected as a clip
FIXTURE_PATHS = {
    "a": project.FOOTAGE_DIR / FIXTURE_A,
    "b": project.FOOTAGE_DIR / FIXTURE_B,
    "c": project.FOOTAGE_DIR / FIXTURE_C,
    "d": project.FOOTAGE_DIR / FIXTURE_D,
}
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_B_POSIX = f"input/footage/{FIXTURE_B}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"
FIXTURE_D_POSIX = f"input/footage/{FIXTURE_D}"

# Outputs produced by the run; removed on exit.
OUT_BUILD_DEFAULT = "___tl_proj_timeline.mp4"  # clip_1 + clip_4 (copy)
OUT_BUILD_MIXED = "___tl_mixed.mp4"            # clip_1 + clip_2 (re-encode)
OUT_BUILD_SILENT = "___tl_silent.mp4"          # clip_1 + clip_3 (re-encode)
PRODUCED_OUTPUTS = [OUT_BUILD_DEFAULT, OUT_BUILD_MIXED, OUT_BUILD_SILENT]


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def create_fixtures() -> None:
    """Generate the four fixture files (A/B audio+video, C video-only, D audio-only)."""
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
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:a", "libmp3lame", "-b:a", "128k",
            str(FIXTURE_PATHS["d"]),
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
# project lifecycle
# ---------------------------------------------------------------------------


def test_create_project(server) -> None:
    payload = call(server, "create_timeline_project", {"name": PROJECT_NAME})
    path = project.PROJECT_ROOT / "projects" / f"{PROJECT_NAME}.json"
    ok = (
        payload["project"] == PROJECT_NAME
        and payload["project_file"] == f"projects/{PROJECT_NAME}.json"
        and path.is_file()
    )
    record("create_project", ok, json.dumps(payload))


def test_create_project_duplicate(server) -> None:
    text = call_expect_error(
        server, "create_timeline_project", {"name": PROJECT_NAME}
    )
    record("create_project_duplicate", "already exists" in text, _first(text))


def test_create_project_invalid_names(server) -> None:
    cases = {
        "a/b": "bare name",
        "..": "must not be empty",
        "": "must not be empty",
        "C:foo": "drive or root",
    }
    details = []
    ok = True
    for raw, expected in cases.items():
        text = call_expect_error(
            server, "create_timeline_project", {"name": raw}
        )
        matched = expected in text
        ok = ok and matched
        details.append(f"{raw!r}: {'ok' if matched else text[:60]}")
    record("create_project_invalid_names", ok, "; ".join(details))


def test_get_project_empty(server) -> None:
    payload = call(server, "get_timeline_project", {"name": PROJECT_NAME})
    ok = (
        payload["version"] == timeline.TIMELINE_FORMAT_VERSION
        and payload["name"] == PROJECT_NAME
        and payload["clips"] == []
        and payload["builds"] == []
    )
    record("get_project_empty", ok, json.dumps(payload))


def test_get_project_missing(server) -> None:
    text = call_expect_error(
        server, "get_timeline_project", {"name": "___tl_no_such_project"}
    )
    record("get_project_missing", "no timeline project" in text, _first(text))


# ---------------------------------------------------------------------------
# add_timeline_clip
# ---------------------------------------------------------------------------


def test_add_clip_a(server) -> None:
    payload = call(
        server,
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": FIXTURE_A_POSIX, "label": "intro"},
    )
    clip = payload["clip"]
    ok = (
        clip["id"] == "clip_1"
        and clip["path"] == FIXTURE_A_POSIX
        and clip["label"] == "intro"
        and clip["width"] == 320
        and clip["height"] == 240
        and clip["fps"] == 25
        and clip["video_codec"] == "h264"
        and clip["audio_codec"] == "aac"
        and payload["clip_count"] == 1
    )
    record("add_clip_a", ok, json.dumps(clip))


def test_add_clip_b(server) -> None:
    payload = call(
        server, "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_B_POSIX}
    )
    clip = payload["clip"]
    ok = (
        clip["id"] == "clip_2"
        and clip["width"] == 640
        and clip["height"] == 480
        and clip["fps"] == 10
        and clip["label"] is None
        and payload["clip_count"] == 2
    )
    record("add_clip_b", ok, json.dumps(clip))


def test_add_clip_c_video_only(server) -> None:
    payload = call(
        server, "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_C_POSIX}
    )
    clip = payload["clip"]
    ok = (
        clip["id"] == "clip_3"
        and clip["audio_codec"] is None
        and clip["audio_channels"] is None
        and payload["clip_count"] == 3
    )
    record("add_clip_c_video_only", ok, json.dumps(clip))


def test_add_clip_duplicate_path_allowed(server) -> None:
    payload = call(
        server, "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_A_POSIX}
    )
    clip = payload["clip"]
    ok = clip["id"] == "clip_4" and clip["path"] == FIXTURE_A_POSIX
    record("add_clip_duplicate_path_allowed", ok, json.dumps(clip))


def test_add_clip_outside_input(server) -> None:
    text = call_expect_error(
        server,
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": "DECISIONS.md"},
    )
    record(
        "add_clip_outside_input",
        "asset paths must live inside" in text,
        _first(text),
    )


def test_add_clip_missing_file(server) -> None:
    text = call_expect_error(
        server,
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": "input/footage/no_such_clip.mp4"},
    )
    record("add_clip_missing_file", "not an existing file" in text, _first(text))


def test_add_clip_audio_only_rejected(server) -> None:
    text = call_expect_error(
        server, "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_D_POSIX}
    )
    record(
        "add_clip_audio_only_rejected",
        "exactly one video stream" in text,
        _first(text),
    )


# ---------------------------------------------------------------------------
# build_timeline
# ---------------------------------------------------------------------------


def test_build_unknown_clip(server) -> None:
    text = call_expect_error(
        server,
        "build_timeline",
        {"name": PROJECT_NAME, "clip_ids": ["clip_99"]},
    )
    record("build_unknown_clip", "not in timeline project" in text, _first(text))


def test_build_empty_clip_ids(server) -> None:
    text = call_expect_error(
        server, "build_timeline", {"name": PROJECT_NAME, "clip_ids": []}
    )
    record("build_empty_clip_ids", "must not be empty" in text, _first(text))


def test_build_copy_default_name(server) -> None:
    # clip_1 + clip_4 are the same file: fully compatible -> stream copy.
    payload = call(
        server,
        "build_timeline",
        {"name": PROJECT_NAME, "clip_ids": ["clip_1", "clip_4"]},
    )
    out_path = project.OUTPUT_DIR / OUT_BUILD_DEFAULT
    summary = probe_mod.probe_media(out_path) if out_path.is_file() else {}
    video = summary.get("video") or []
    audio = summary.get("audio") or []
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["project"] == PROJECT_NAME
        and payload["method"] == "copy"
        and payload["output"] == f"output/{OUT_BUILD_DEFAULT}"
        and payload["clip_ids"] == ["clip_1", "clip_4"]
        and len(payload["clips"]) == 2
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 3.5 <= duration <= 4.5
        and payload.get("build_id") == "build_1"
        and len(video) == 1
        and len(audio) == 1
    )
    record("build_copy_default_name", ok, json.dumps(payload))


def test_build_reencode_mixed(server) -> None:
    # clip_1 (320x240@25) + clip_2 (640x480@10): incompatible -> re-encode.
    payload = call(
        server,
        "build_timeline",
        {
            "name": PROJECT_NAME,
            "clip_ids": ["clip_1", "clip_2"],
            "output_name": OUT_BUILD_MIXED,
        },
    )
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["method"] == "re-encode"
        and payload["output"] == f"output/{OUT_BUILD_MIXED}"
        and duration is not None
        and 3.5 <= duration <= 4.5
        and payload.get("build_id") == "build_2"
    )
    record("build_reencode_mixed", ok, json.dumps(payload))


def test_build_reencode_silent_clip(server) -> None:
    # clip_1 (audio) + clip_3 (video only): re-encode with silent audio for C.
    payload = call(
        server,
        "build_timeline",
        {
            "name": PROJECT_NAME,
            "clip_ids": ["clip_1", "clip_3"],
            "output_name": OUT_BUILD_SILENT,
        },
    )
    duration = payload.get("output_duration_seconds")
    ok = (
        payload["method"] == "re-encode"
        and payload["output"] == f"output/{OUT_BUILD_SILENT}"
        and duration is not None
        and 3.5 <= duration <= 4.5
        and payload.get("build_id") == "build_3"
    )
    record("build_reencode_silent_clip", ok, json.dumps(payload))


def test_build_refuses_overwrite(server) -> None:
    text = call_expect_error(
        server,
        "build_timeline",
        {"name": PROJECT_NAME, "clip_ids": ["clip_1", "clip_4"]},
    )
    record("build_refuses_overwrite", "already exists" in text, _first(text))


# ---------------------------------------------------------------------------
# list / get / delete
# ---------------------------------------------------------------------------


def test_list_projects(server) -> None:
    payload = call(server, "list_timeline_projects", {})
    entry = next(
        (item for item in payload["projects"] if item["name"] == PROJECT_NAME),
        None,
    )
    ok = (
        entry is not None
        and entry["clip_count"] == 4
        and entry["build_count"] == 3
        and payload["count"] == len(payload["projects"])
    )
    record("list_projects", ok, json.dumps(entry))


def test_get_project_records(server) -> None:
    payload = call(server, "get_timeline_project", {"name": PROJECT_NAME})
    clips = {clip["id"]: clip for clip in payload["clips"]}
    builds = payload["builds"]
    ok = (
        clips.get("clip_1", {}).get("label") == "intro"
        and len(builds) == 3
        and builds[0]["id"] == "build_1"
        and builds[0]["method"] == "copy"
        and builds[0]["clip_ids"] == ["clip_1", "clip_4"]
        and builds[0]["output"] == f"output/{OUT_BUILD_DEFAULT}"
        and builds[0]["bytes"] > 0
        and builds[1]["id"] == "build_2"
        and builds[1]["method"] == "re-encode"
        and builds[1]["output"] == f"output/{OUT_BUILD_MIXED}"
        and builds[2]["id"] == "build_3"
        and builds[2]["output"] == f"output/{OUT_BUILD_SILENT}"
    )
    record("get_project_records", ok, json.dumps([b["id"] for b in builds]))


def test_build_reprobes_missing_file(server) -> None:
    # clip_3's file disappears after the clip was added: the build must
    # re-probe and fail with a clear per-clip message (D-021).
    FIXTURE_PATHS["c"].unlink(missing_ok=True)
    text = call_expect_error(
        server, "build_timeline", {"name": PROJECT_NAME, "clip_ids": ["clip_3"]}
    )
    record(
        "build_reprobes_missing_file",
        "not an existing file" in text and "clip_3" in text,
        _first(text),
    )


def test_delete_project_keeps_renders(server) -> None:
    payload = call(server, "delete_timeline_project", {"name": PROJECT_NAME})
    gone = not (project.PROJECT_ROOT / "projects" / f"{PROJECT_NAME}.json").exists()
    listing = call(server, "list_timeline_projects", {})
    names = [item["name"] for item in listing["projects"]]
    renders_kept = all(
        (project.OUTPUT_DIR / name).is_file() for name in PRODUCED_OUTPUTS
    )
    ok = (
        payload["deleted"] is True
        and payload["clips_removed"] == 4
        and payload["builds_removed"] == 3
        and "kept" in payload["note"]
        and gone
        and PROJECT_NAME not in names
        and renders_kept
    )
    record("delete_project_keeps_renders", ok, json.dumps(payload))


def test_get_project_after_delete(server) -> None:
    text = call_expect_error(
        server, "get_timeline_project", {"name": PROJECT_NAME}
    )
    record("get_project_after_delete", "no timeline project" in text, _first(text))


# ---------------------------------------------------------------------------


def main() -> int:
    project.ensure_project_dirs()
    server = create_server()
    # Isolate the registry so test renders don't pollute the real
    # .registry/assets.json (matches test_asset_registry's approach).
    tmp_dir = project.PROJECT_ROOT / ".registry-test-tl"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True)
    orig_dir = asset_registry.REGISTRY_DIR
    orig_file = asset_registry.REGISTRY_FILE
    asset_registry.REGISTRY_DIR = tmp_dir
    asset_registry.REGISTRY_FILE = tmp_dir / "assets.json"
    try:
        test_fixture_creation()
        test_create_project(server)
        test_create_project_duplicate(server)
        test_create_project_invalid_names(server)
        test_get_project_empty(server)
        test_get_project_missing(server)
        test_add_clip_a(server)
        test_add_clip_b(server)
        test_add_clip_c_video_only(server)
        test_add_clip_duplicate_path_allowed(server)
        test_add_clip_outside_input(server)
        test_add_clip_missing_file(server)
        test_add_clip_audio_only_rejected(server)
        test_build_unknown_clip(server)
        test_build_empty_clip_ids(server)
        test_build_copy_default_name(server)
        test_build_reencode_mixed(server)
        test_build_reencode_silent_clip(server)
        test_build_refuses_overwrite(server)
        test_list_projects(server)
        test_get_project_records(server)
        test_build_reprobes_missing_file(server)
        test_delete_project_keeps_renders(server)
        test_get_project_after_delete(server)
    finally:
        asset_registry.REGISTRY_DIR = orig_dir
        asset_registry.REGISTRY_FILE = orig_file
        shutil.rmtree(tmp_dir, ignore_errors=True)
        for path in FIXTURE_PATHS.values():
            path.unlink(missing_ok=True)
        for name in PRODUCED_OUTPUTS:
            (project.OUTPUT_DIR / name).unlink(missing_ok=True)
        # Any project document left behind by a failed run (the normal path
        # deletes it in test_delete_project_keeps_renders).
        for path in (project.PROJECT_ROOT / "projects").glob("___tl_*.json"):
            path.unlink(missing_ok=True)
    failures = [item for item in RESULTS if item[1] != "PASS"]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())