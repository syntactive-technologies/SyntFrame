"""Caption-tool tests: fixture generation + in-process tool calls.

Creates two synthetic clips under input/footage/ (one with audio, one video
only), then drives add_captions through ``create_server()`` +
``MCPServer.call_tool`` (no transport needed): multi-caption renders, custom
styles, special characters, duration clamping, and the validation/error
paths. Every fixture and every output produced by the run is removed on exit
so the project tree stays clean.

Run: venv\\Scripts\\python.exe tests\\test_captions.py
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

FIXTURE_A = "___cap_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_C = "___cap_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_PATHS = {
    "a": project.FOOTAGE_DIR / FIXTURE_A,
    "c": project.FOOTAGE_DIR / FIXTURE_C,
}
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"

# Outputs produced by the run; removed on exit.
OUT_BASIC = "___cap_a_basic.mp4"
OUT_STYLED = "___cap_a_styled.mp4"
OUT_SPECIAL = "___cap_a_special.mp4"
OUT_CLAMPED = "___cap_a_clamped.mp4"
OUT_VIDEO_ONLY = "___cap_c_video.mp4"
OUT_OVERWRITE = "___cap_overwrite.mp4"
PRODUCED_OUTPUTS = [
    OUT_BASIC,
    OUT_STYLED,
    OUT_SPECIAL,
    OUT_CLAMPED,
    OUT_VIDEO_ONLY,
    OUT_OVERWRITE,
]


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def create_fixtures() -> None:
    """Generate the two fixture clips (A with audio, C video-only)."""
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


def probe_out(name: str) -> dict[str, Any]:
    return probe_mod.probe_media(project.OUTPUT_DIR / name)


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
# add_captions — happy paths
# ---------------------------------------------------------------------------


def test_captions_basic(server) -> None:
    payload = call(
        server,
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
    ok = (
        payload["output"] == f"output/{OUT_BASIC}"
        and payload["caption_count"] == 2
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and out_path.is_file()
    )
    record("captions_basic", ok, json.dumps(payload))


def test_captions_custom_styles(server) -> None:
    # Mixed styles in one render: georgia bold with a box on top, big golden
    # centered text with a wide outline, default-styled bottom caption.
    payload = call(
        server,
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
    ok = (
        payload["caption_count"] == 3
        and payload["output_size_bytes"] > 0
        and duration is not None
        and 1.8 <= duration <= 2.2
        and (summary.get("video") or [{}])[0].get("width") == 320
        and out_path.is_file()
    )
    record("captions_custom_styles", ok, json.dumps(payload))


def test_captions_special_characters(server) -> None:
    # Quotes, colons, commas, unicode, percent, and a newline must survive
    # via textfile plumbing without breaking the filtergraph.
    text = "It's a test: 'quoted, commas' — 100% ✓\nsecond line"
    payload = call(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": text, "start": 0.1, "end": 1.9}],
            "output_name": OUT_SPECIAL,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_SPECIAL
    ok = (
        payload["caption_count"] == 1
        and payload["output_size_bytes"] > 0
        and out_path.is_file()
    )
    record("captions_special_characters", ok, json.dumps(payload))


def test_captions_end_clamped(server) -> None:
    # end past the duration clamps; the flag must be reported.
    payload = call(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "first", "start": 0.0, "end": 99.0},
            ],
            "output_name": OUT_CLAMPED,
        },
    )
    ok = (
        payload["end_clamped_to_duration"] is True
        and payload["output_size_bytes"] > 0
    )
    record("captions_end_clamped", ok, json.dumps(payload))


def test_captions_video_only(server) -> None:
    # No audio stream: -map 0:a:0? must not fail the render.
    payload = call(
        server,
        "add_captions",
        {
            "input": FIXTURE_C_POSIX,
            "captions": [{"text": "silent clip", "start": 0.5, "end": 1.5}],
            "output_name": OUT_VIDEO_ONLY,
        },
    )
    out_path = project.OUTPUT_DIR / OUT_VIDEO_ONLY
    ok = (
        payload["caption_count"] == 1
        and payload["output_size_bytes"] > 0
        and out_path.is_file()
    )
    record("captions_video_only", ok, json.dumps(payload))


# ---------------------------------------------------------------------------
# add_captions — validation errors
# ---------------------------------------------------------------------------


def test_captions_empty_list(server) -> None:
    text = call_expect_error(
        server, "add_captions", {"input": FIXTURE_A_POSIX, "captions": []}
    )
    record("captions_empty_list", "non-empty" in text, _first(text))


def test_captions_not_a_list(server) -> None:
    text = call_expect_error(
        server, "add_captions", {"input": FIXTURE_A_POSIX, "captions": "hello"}
    )
    record("captions_not_a_list", "non-empty list" in text, _first(text))


def test_captions_item_not_object(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {"input": FIXTURE_A_POSIX, "captions": ["just a string"]},
    )
    record("captions_item_not_object", "must be an object" in text, _first(text))


def test_captions_missing_text(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {"input": FIXTURE_A_POSIX, "captions": [{"start": 0.0, "end": 1.0}]},
    )
    record("captions_missing_text", "text must be" in text, _first(text))


def test_captions_missing_start(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {"input": FIXTURE_A_POSIX, "captions": [{"text": "hi", "end": 1.0}]},
    )
    record("captions_missing_start", "start" in text, _first(text))


def test_captions_end_before_start(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 1.5, "end": 0.5}],
        },
    )
    record(
        "captions_end_before_start",
        "must be greater than start" in text,
        _first(text),
    )


def test_captions_start_beyond_duration(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "late", "start": 5.0, "end": 6.0}],
        },
    )
    record(
        "captions_start_beyond_duration",
        "beyond the input duration" in text,
        _first(text),
    )


def test_captions_negative_start(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": -1.0, "end": 1.0}],
        },
    )
    record("captions_negative_start", "must be >= 0" in text, _first(text))


def test_captions_unknown_field(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "colour": "red"}
            ],
        },
    )
    record("captions_unknown_field", "unknown field" in text, _first(text))


def test_captions_effects_reserved(server) -> None:
    text = call_expect_error(
        server,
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
    record(
        "captions_effects_reserved",
        "reserved" in text and "not supported yet" in text,
        _first(text),
    )


def test_captions_bad_font(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "font": "no_such_font_xyz"}
            ],
        },
    )
    record("captions_bad_font", "not found" in text, _first(text))


def test_captions_missing_font_file(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "font": "fonts/nope.ttf"}
            ],
        },
    )
    record("captions_missing_font_file", "font file not found" in text, _first(text))


def test_captions_bad_align(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "align": "middle"}
            ],
        },
    )
    record("captions_bad_align", "align must be one of" in text, _first(text))


def test_captions_bad_color(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "color": "not a color!"}
            ],
        },
    )
    record("captions_bad_color", "must be a color" in text, _first(text))


def test_captions_bad_size(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "size": 0}
            ],
        },
    )
    record("captions_bad_size", "must be between 1 and 1000" in text, _first(text))


def test_captions_bad_outline_width(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [
                {"text": "hi", "start": 0.0, "end": 1.0, "outline_width": -1}
            ],
        },
    )
    record(
        "captions_bad_outline_width",
        "must be between 0 and 20" in text,
        _first(text),
    )


# ---------------------------------------------------------------------------
# cross-cutting guards
# ---------------------------------------------------------------------------


def test_refuses_overwrite(server) -> None:
    call(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
            "output_name": OUT_OVERWRITE,
        },
    )
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
            "output_name": OUT_OVERWRITE,
        },
    )
    record("refuses_overwrite", "already exists" in text, _first(text))


def test_output_name_traversal(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": FIXTURE_A_POSIX,
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
            "output_name": "sub/cap.mp4",
        },
    )
    record("output_name_traversal", "bare filename" in text, _first(text))


def test_missing_input(server) -> None:
    text = call_expect_error(
        server,
        "add_captions",
        {
            "input": "input/footage/nope.mp4",
            "captions": [{"text": "hi", "start": 0.0, "end": 1.0}],
        },
    )
    record("missing_input", bool(text), _first(text))


# ---------------------------------------------------------------------------


def main() -> int:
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
        test_captions_basic(server)
        test_captions_custom_styles(server)
        test_captions_special_characters(server)
        test_captions_end_clamped(server)
        test_captions_video_only(server)
        test_captions_empty_list(server)
        test_captions_not_a_list(server)
        test_captions_item_not_object(server)
        test_captions_missing_text(server)
        test_captions_missing_start(server)
        test_captions_end_before_start(server)
        test_captions_start_beyond_duration(server)
        test_captions_negative_start(server)
        test_captions_unknown_field(server)
        test_captions_effects_reserved(server)
        test_captions_bad_font(server)
        test_captions_missing_font_file(server)
        test_captions_bad_align(server)
        test_captions_bad_color(server)
        test_captions_bad_size(server)
        test_captions_bad_outline_width(server)
        test_refuses_overwrite(server)
        test_output_name_traversal(server)
        test_missing_input(server)
    finally:
        asset_registry.REGISTRY_DIR = orig_dir
        asset_registry.REGISTRY_FILE = orig_file
        shutil.rmtree(tmp_dir, ignore_errors=True)
        for path in FIXTURE_PATHS.values():
            path.unlink(missing_ok=True)
        for name in PRODUCED_OUTPUTS:
            (project.OUTPUT_DIR / name).unlink(missing_ok=True)
    failures = [item for item in RESULTS if item[1] != "PASS"]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
