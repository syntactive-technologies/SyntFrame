"""Media-composition tool tests: fixture generation + in-process tool calls.

Creates synthetic fixtures under input/ (footage clips with/without audio, a
looped background track, a short sound effect, and a still image in the
resource tree), then drives compose_media through ``create_server()`` +
``MCPServer.call_tool`` (no transport needed): music mix/replace/start,
sound effects, full and embedded image overlays, a combined render, the
video-only-input path, default output naming, and the validation/error paths.
Every fixture and every output produced by the run is removed on exit so the
project tree stays clean.

Run: venv\\Scripts\\python.exe tests\\test_compose_media.py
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

# Footage fixtures
FIX_A = "___comp_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIX_C = "___comp_c.mp4"  # 2 s, 320x240@25, video only (no audio)
# Resource fixtures
FIX_BGM = "___comp_bgm.mp3"  # 5 s sine — longer than the video, must loop/trim
FIX_SFX = "___comp_sfx.mp3"  # 0.3 s beep
FIX_IMG = "___comp_overlay.png"  # 100x60 solid-blue still

FIXTURE_PATHS = {
    "a": project.FOOTAGE_DIR / FIX_A,
    "c": project.FOOTAGE_DIR / FIX_C,
    "bgm": project.RESOURCES_DIR / "audio" / FIX_BGM,
    "sfx": project.RESOURCES_DIR / "audio" / FIX_SFX,
    "img": project.RESOURCES_DIR / "images" / FIX_IMG,
}
FIX_A_POSIX = f"input/footage/{FIX_A}"
FIX_C_POSIX = f"input/footage/{FIX_C}"
FIX_BGM_POSIX = f"input/resources/audio/{FIX_BGM}"
FIX_SFX_POSIX = f"input/resources/audio/{FIX_SFX}"
FIX_IMG_POSIX = f"input/resources/images/{FIX_IMG}"

# Outputs produced by the run; removed on exit.
OUT_MIX = "___comp_mix.mp4"
OUT_REPLACE = "___comp_replace.mp4"
OUT_START = "___comp_start.mp4"
OUT_SFX = "___comp_sfx.mp4"
OUT_EMBED = "___comp_embed.mp4"
OUT_FULL = "___comp_full.mp4"
OUT_ALL = "___comp_all.mp4"
OUT_VIDEO_ONLY = "___comp_videoonly.mp4"
OUT_DEFAULT = "___comp_a_composed.mp4"
OUT_OVERWRITE = "___comp_overwrite.mp4"
PRODUCED_OUTPUTS = [
    OUT_MIX,
    OUT_REPLACE,
    OUT_START,
    OUT_SFX,
    OUT_EMBED,
    OUT_FULL,
    OUT_ALL,
    OUT_VIDEO_ONLY,
    OUT_DEFAULT,
    OUT_OVERWRITE,
]


def record(name: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))


def create_fixtures() -> None:
    """Generate the footage clips and resource files used by the suite."""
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
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:a", "libmp3lame", "-q:a", "4",
            str(FIXTURE_PATHS["bgm"]),
        ],
        timeout=120,
    )
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "sine=frequency=880:duration=0.3",
            "-c:a", "libmp3lame", "-q:a", "4",
            str(FIXTURE_PATHS["sfx"]),
        ],
        timeout=120,
    )
    runner.run_ffmpeg(
        [
            "-f", "lavfi", "-i", "color=c=0x3366cc:s=100x60",
            "-frames:v", "1",
            str(FIXTURE_PATHS["img"]),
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


def duration_ok(payload: dict[str, Any], low: float = 1.8, high: float = 2.2) -> bool:
    duration = payload.get("output_duration_seconds")
    return duration is not None and low <= duration <= high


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
# compose_media — happy paths
# ---------------------------------------------------------------------------


def test_music_mix(server) -> None:
    payload = call(
        server,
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
    record("music_mix", ok, json.dumps(payload))


def test_music_replace(server) -> None:
    payload = call(
        server,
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
    record("music_replace", ok, json.dumps(payload))


def test_music_start_offset(server) -> None:
    payload = call(
        server,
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
    record("music_start_offset", ok, json.dumps(payload))


def test_sound_effects(server) -> None:
    payload = call(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "sound_effects": [
                {"file": FIX_SFX_POSIX, "start": 0.3},
                {"file": FIX_SFX_POSIX, "start": 1.2, "volume": 0.5},
            ],
            "output_name": OUT_SFX,
        },
    )
    summary = probe_out(OUT_SFX)
    ok = (
        payload["sound_effect_count"] == 2
        and duration_ok(payload)
        and (summary.get("audio") or []) != []
        and (project.OUTPUT_DIR / OUT_SFX).is_file()
    )
    record("sound_effects", ok, json.dumps(payload))


def test_images_embed(server) -> None:
    payload = call(
        server,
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
    record("images_embed", ok, json.dumps(payload))


def test_images_full(server) -> None:
    payload = call(
        server,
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
    record("images_full", ok, json.dumps(payload))


def test_all_sections_combined(server) -> None:
    payload = call(
        server,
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
    record("all_sections_combined", ok, json.dumps(payload))


def test_video_only_input(server) -> None:
    # Fixture C has no audio track; mix mode must still produce output whose
    # audio comes entirely from the (looped) background track.
    payload = call(
        server,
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
    record("video_only_input", ok, json.dumps(payload))


def test_default_output_name(server) -> None:
    payload = call(
        server,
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
    record("default_output_name", ok, json.dumps(payload))


# ---------------------------------------------------------------------------
# compose_media — validation and error paths
# ---------------------------------------------------------------------------


def test_no_sections(server) -> None:
    text = call_expect_error(
        server, "compose_media", {"input": FIX_A_POSIX}
    )
    record("no_sections", "nothing to compose" in text, _first(text))


def test_missing_music_file(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": "input/resources/audio/___comp_missing.mp3"},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("missing_music_file", "not found" in text.lower() or "missing" in text.lower(), _first(text))


def test_music_file_without_audio_stream(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_IMG_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("music_file_without_audio_stream", "no audio stream" in text, _first(text))


def test_image_file_without_video_stream(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_BGM_POSIX, "start": 0.0}],
            "output_name": OUT_OVERWRITE,
        },
    )
    record("image_file_without_video_stream", "no video/image stream" in text, _first(text))


def test_bad_music_mode(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "mode": "overlay"},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("bad_music_mode", "music.mode" in text, _first(text))


def test_full_mode_rejects_position(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 0.0, "mode": "full", "position": "center"}],
            "output_name": OUT_OVERWRITE,
        },
    )
    record("full_mode_rejects_position", "'embed' mode" in text, _first(text))


def test_start_beyond_duration(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "start": 5.0},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("start_beyond_duration", "beyond the input duration" in text, _first(text))


def test_end_before_start(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 1.0, "end": 0.5}],
            "output_name": OUT_OVERWRITE,
        },
    )
    record("end_before_start", "greater than start" in text, _first(text))


def test_bad_volume(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "volume": 5},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("bad_volume", "between 0 and 2" in text, _first(text))


def test_unknown_field(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX, "loop": True},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("unknown_field", "unknown field" in text, _first(text))


def test_bad_width_pct(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 0.0, "width_pct": 200}],
            "output_name": OUT_OVERWRITE,
        },
    )
    record("bad_width_pct", "width_pct" in text, _first(text))


def test_bad_position(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "images": [{"file": FIX_IMG_POSIX, "start": 0.0, "position": "middle"}],
            "output_name": OUT_OVERWRITE,
        },
    )
    record("bad_position", "images[0].position" in text, _first(text))


def test_refuses_overwrite(server) -> None:
    call(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("refuses_overwrite", "exists" in text.lower(), _first(text))


def test_output_name_traversal(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": FIX_BGM_POSIX},
            "output_name": "../___comp_evil.mp4",
        },
    )
    record("output_name_traversal", "output" in text.lower(), _first(text))


def test_resource_path_traversal(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": FIX_A_POSIX,
            "music": {"file": "input/resources/audio/../../footage/___comp_a.mp4"},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("resource_path_traversal", text.strip() != "", _first(text))


def test_missing_input(server) -> None:
    text = call_expect_error(
        server,
        "compose_media",
        {
            "input": "input/footage/___comp_nonexistent.mp4",
            "music": {"file": FIX_BGM_POSIX},
            "output_name": OUT_OVERWRITE,
        },
    )
    record("missing_input", text.strip() != "", _first(text))


# ---------------------------------------------------------------------------
# entrypoint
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
        # Defensive: clear any artifacts a previously aborted run left behind,
        # since compose_media refuses to overwrite existing outputs.
        for name in PRODUCED_OUTPUTS:
            (project.OUTPUT_DIR / name).unlink(missing_ok=True)
        test_fixture_creation()
        test_music_mix(server)
        test_music_replace(server)
        test_music_start_offset(server)
        test_sound_effects(server)
        test_images_embed(server)
        test_images_full(server)
        test_all_sections_combined(server)
        test_video_only_input(server)
        test_default_output_name(server)
        test_no_sections(server)
        test_missing_music_file(server)
        test_music_file_without_audio_stream(server)
        test_image_file_without_video_stream(server)
        test_bad_music_mode(server)
        test_full_mode_rejects_position(server)
        test_start_beyond_duration(server)
        test_end_before_start(server)
        test_bad_volume(server)
        test_unknown_field(server)
        test_bad_width_pct(server)
        test_bad_position(server)
        test_refuses_overwrite(server)
        test_output_name_traversal(server)
        test_resource_path_traversal(server)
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
