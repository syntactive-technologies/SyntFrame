"""M5.1 timeline tests: fixture generation + in-process tool calls.

Generates the synthetic clips once per session through the ``clips``
fixture (two compatible-parameter clips, a video-only clip, and an
audio-only file that must be rejected as a clip) inside the isolated
project tree provided by the ``project_root`` fixture, then drives the
six timeline tools through the in-process ``call``/``call_error``
fixtures (no transport needed).

The suite is one sequential lifecycle: the tests run in definition
order and share the ``___tl_proj`` project (clips clip_1..clip_4 and
builds build_1..build_3 accumulate across tests), mirroring the
original standalone script. Do not randomize or parallelize this module.
Tests whose tool calls read fixture media request the session-scoped
``clips`` fixture even when the body only uses POSIX path constants,
so generation is guaranteed.

Run: pytest tests/test_timeline.py
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from video_editor import project, timeline
from video_editor.media import probe as probe_mod

PROJECT_NAME = "___tl_proj"

FIXTURE_A = "___tl_a.mp4"  # 2 s, 320x240@25, 440 Hz sine (audio+video)
FIXTURE_B = "___tl_b.mp4"  # 2 s, 640x480@10, 880 Hz sine (incompatible)
FIXTURE_C = "___tl_c.mp4"  # 2 s, 320x240@25, video only (no audio)
FIXTURE_D = "___tl_d.mp3"  # 2 s audio only — must be rejected as a clip

# Tool arguments are project-relative POSIX paths (resolved against the
# patched project root by the server); the ``clips`` fixture guarantees
# the files exist.
FIXTURE_A_POSIX = f"input/footage/{FIXTURE_A}"
FIXTURE_B_POSIX = f"input/footage/{FIXTURE_B}"
FIXTURE_C_POSIX = f"input/footage/{FIXTURE_C}"
FIXTURE_D_POSIX = f"input/footage/{FIXTURE_D}"

# The renders produced from ___tl_proj by the lifecycle, before its
# deletion; verified to survive project deletion (renders are kept when
# a project document is removed). The geometry builds below are produced
# from the separate ___tl_geom project and run *after*
# test_delete_project_keeps_renders, so they are not part of this check.
OUT_BUILD_DEFAULT = "___tl_proj_timeline.mp4"   # clip_1 + clip_4 (copy)
OUT_BUILD_MIXED = "___tl_mixed.mp4"             # clip_1 + clip_2 (re-encode)
OUT_BUILD_SILENT = "___tl_silent.mp4"           # clip_1 + clip_3 (re-encode)
OUT_BUILD_TRIMMED = "___tl_trimmed.mp4"         # clip_5 + clip_4 (trim -> re-encode)
OUT_BUILD_TRIM_SILENT = "___tl_trim_silent.mp4"  # clip_6 + clip_1 (trim + silence)
OUT_BUILD_GEOMETRY_FIT = "___tl_geom_fit.mp4"   # clip_1 + clip_2, geometry="fit"
OUT_BUILD_GEOMETRY_MAX = "___tl_geom_max.mp4"   # clip_1 + clip_2, geometry="max"
PRODUCED_OUTPUTS = [
    OUT_BUILD_DEFAULT, OUT_BUILD_MIXED, OUT_BUILD_SILENT,
    OUT_BUILD_TRIMMED, OUT_BUILD_TRIM_SILENT,
]


def _first(text: str) -> str:
    line = text.strip().splitlines()
    return line[0][:140] if line else ""


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def clips(media) -> dict[str, Path]:
    """Generate the four fixture files (A/B audio+video, C video-only, D audio-only).

    The FFmpeg recipes match the original standalone script byte for
    byte; the conftest ``media`` factory appends the destination path
    itself, so the recipes here carry no output-path argument.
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
            dest="footage", name=FIXTURE_A, timeout=120,
        ),
        "b": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=640x480:rate=10",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
            ],
            dest="footage", name=FIXTURE_B, timeout=120,
        ),
        "c": media.generate(
            [
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=25",
                "-an",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
            ],
            dest="footage", name=FIXTURE_C, timeout=120,
        ),
        "d": media.generate(
            [
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:a", "libmp3lame", "-b:a", "128k",
            ],
            dest="footage", name=FIXTURE_D, timeout=120,
        ),
    }


def test_fixture_creation(clips) -> None:
    sizes = {key: path.stat().st_size for key, path in clips.items()}
    assert all(size > 0 for size in sizes.values()), json.dumps(sizes)


# ---------------------------------------------------------------------------
# project lifecycle
# ---------------------------------------------------------------------------


def test_create_project(call) -> None:
    payload = call("create_timeline_project", {"name": PROJECT_NAME})
    path = project.PROJECT_ROOT / "projects" / f"{PROJECT_NAME}.json"
    assert (
        payload["project"] == PROJECT_NAME
        and payload["project_file"] == f"projects/{PROJECT_NAME}.json"
        and path.is_file()
    ), json.dumps(payload)


def test_create_project_duplicate(call_error) -> None:
    text = call_error("create_timeline_project", {"name": PROJECT_NAME})
    assert "already exists" in text, _first(text)


def test_create_project_invalid_names(call_error) -> None:
    cases = {
        "a/b": "bare name",
        "..": "must not be empty",
        "": "must not be empty",
        "C:foo": "drive or root",
    }
    details = []
    ok = True
    for raw, expected in cases.items():
        text = call_error("create_timeline_project", {"name": raw})
        matched = expected in text
        ok = ok and matched
        details.append(f"{raw!r}: {'ok' if matched else text[:60]}")
    assert ok, "; ".join(details)


def test_get_project_empty(call) -> None:
    payload = call("get_timeline_project", {"name": PROJECT_NAME})
    assert (
        payload["version"] == timeline.TIMELINE_FORMAT_VERSION
        and payload["name"] == PROJECT_NAME
        and payload["clips"] == []
        and payload["builds"] == []
    ), json.dumps(payload)


def test_get_project_missing(call_error) -> None:
    text = call_error("get_timeline_project", {"name": "___tl_no_such_project"})
    assert "no timeline project" in text, _first(text)


# ---------------------------------------------------------------------------
# add_timeline_clip
# ---------------------------------------------------------------------------


def test_add_clip_a(call, clips) -> None:
    payload = call(
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": FIXTURE_A_POSIX, "label": "intro"},
    )
    clip = payload["clip"]
    assert (
        clip["id"] == "clip_1"
        and clip["path"] == FIXTURE_A_POSIX
        and clip["label"] == "intro"
        and clip["width"] == 320
        and clip["height"] == 240
        and clip["fps"] == 25
        and clip["video_codec"] == "h264"
        and clip["audio_codec"] == "aac"
        and payload["clip_count"] == 1
    ), json.dumps(clip)


def test_add_clip_b(call, clips) -> None:
    payload = call(
        "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_B_POSIX}
    )
    clip = payload["clip"]
    assert (
        clip["id"] == "clip_2"
        and clip["width"] == 640
        and clip["height"] == 480
        and clip["fps"] == 10
        and clip["label"] is None
        and payload["clip_count"] == 2
    ), json.dumps(clip)


def test_add_clip_c_video_only(call, clips) -> None:
    payload = call(
        "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_C_POSIX}
    )
    clip = payload["clip"]
    assert (
        clip["id"] == "clip_3"
        and clip["audio_codec"] is None
        and clip["audio_channels"] is None
        and payload["clip_count"] == 3
    ), json.dumps(clip)


def test_add_clip_duplicate_path_allowed(call, clips) -> None:
    payload = call(
        "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_A_POSIX}
    )
    clip = payload["clip"]
    assert (
        clip["id"] == "clip_4" and clip["path"] == FIXTURE_A_POSIX
    ), json.dumps(clip)


def test_add_clip_outside_input(call_error) -> None:
    text = call_error(
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": "DECISIONS.md"},
    )
    assert "asset paths must live inside" in text, _first(text)


def test_add_clip_missing_file(call_error) -> None:
    text = call_error(
        "add_timeline_clip",
        {"name": PROJECT_NAME, "path": "input/footage/no_such_clip.mp4"},
    )
    assert "not an existing file" in text, _first(text)


def test_add_clip_audio_only_rejected(call_error, clips) -> None:
    text = call_error(
        "add_timeline_clip", {"name": PROJECT_NAME, "path": FIXTURE_D_POSIX}
    )
    assert "exactly one video stream" in text, _first(text)


# ---------------------------------------------------------------------------
# build_timeline
# ---------------------------------------------------------------------------


def test_build_unknown_clip(call_error) -> None:
    text = call_error(
        "build_timeline",
        {"name": PROJECT_NAME, "clip_ids": ["clip_99"]},
    )
    assert "not in timeline project" in text, _first(text)


def test_build_empty_clip_ids(call_error) -> None:
    text = call_error("build_timeline", {"name": PROJECT_NAME, "clip_ids": []})
    assert "must not be empty" in text, _first(text)


def test_build_copy_default_name(call, clips) -> None:
    # clip_1 + clip_4 are the same file: fully compatible -> stream copy.
    payload = call(
        "build_timeline",
        {"name": PROJECT_NAME, "clip_ids": ["clip_1", "clip_4"]},
    )
    out_path = project.OUTPUT_DIR / OUT_BUILD_DEFAULT
    summary = probe_mod.probe_media(out_path) if out_path.is_file() else {}
    video = summary.get("video") or []
    audio = summary.get("audio") or []
    duration = payload.get("output_duration_seconds")
    assert (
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
    ), json.dumps(payload)


def test_build_reencode_mixed(call, clips) -> None:
    payload = call(
        "build_timeline",
        {
            "name": PROJECT_NAME,
            "clip_ids": ["clip_1", "clip_2"],
            "output_name": OUT_BUILD_MIXED,
        },
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "re-encode"
        and payload["output"] == f"output/{OUT_BUILD_MIXED}"
        and duration is not None
        and 3.5 <= duration <= 4.5
        and payload.get("build_id") == "build_2"
    ), json.dumps(payload)


def test_build_reencode_silent_clip(call, clips) -> None:
    payload = call(
        "build_timeline",
        {
            "name": PROJECT_NAME,
            "clip_ids": ["clip_1", "clip_3"],
            "output_name": OUT_BUILD_SILENT,
        },
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "re-encode"
        and payload["output"] == f"output/{OUT_BUILD_SILENT}"
        and duration is not None
        and 3.5 <= duration <= 4.5
        and payload.get("build_id") == "build_3"
    ), json.dumps(payload)


def test_build_refuses_overwrite(call_error, clips) -> None:
    text = call_error(
        "build_timeline",
        {"name": PROJECT_NAME, "clip_ids": ["clip_1", "clip_4"]},
    )
    assert "already exists" in text, _first(text)


def test_build_applies_source_trim(call, clips) -> None:
    # clip_5 is FIXTURE_A (25 fps, 2 s) with source_in_frame=10 and
    # source_out_frame=40: a 1.0 s segment, even though the file is 2 s.
    # clip_5 + clip_4 (the same file) are otherwise stream-copy compatible,
    # so the trim must
    # force the re-encode path (frame-accurate cuts cannot be stream-copied).
    added = call(
        "add_timeline_clip",
        {
            "name": PROJECT_NAME,
            "path": FIXTURE_A_POSIX,
            "label": "trimmed",
            "source_in_frame": 10,
            "source_out_frame": 40,
        },
    )
    added_id = added["clip"]["id"]
    payload = call(
        "build_timeline",
        {
            "name": PROJECT_NAME,
            "clip_ids": [added_id, "clip_4"],
            "output_name": OUT_BUILD_TRIMMED,
        },
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "re-encode"
        and payload["output"] == f"output/{OUT_BUILD_TRIMMED}"
        and payload["clip_ids"] == [added_id, "clip_4"]
        and payload["clips"][0]["source_in_frame"] == 10
        and payload["clips"][0]["source_out_frame"] == 40
        and payload["clips"][1]["source_in_frame"] == 0
        and payload["clips"][1]["source_out_frame"] is None
        and duration is not None
        and 2.7 <= duration <= 3.3
        and payload.get("build_id") == "build_4"
    ), json.dumps(payload)


def test_build_applies_trim_with_silent_clip(call, clips) -> None:
    # clip_6 is FIXTURE_C (video-only, 25 fps, 2 s) trimmed to frames 0..10
    # (0.4 s). The synthesized silence must cover only the trimmed length:
    # a full-file silence would make the output ~4 s instead of ~2.4 s.
    added = call(
        "add_timeline_clip",
        {
            "name": PROJECT_NAME,
            "path": FIXTURE_C_POSIX,
            "label": "trimmed-silent",
            "source_in_frame": 0,
            "source_out_frame": 10,
        },
    )
    added_id = added["clip"]["id"]
    payload = call(
        "build_timeline",
        {
            "name": PROJECT_NAME,
            "clip_ids": [added_id, "clip_1"],
            "output_name": OUT_BUILD_TRIM_SILENT,
        },
    )
    duration = payload.get("output_duration_seconds")
    assert (
        payload["method"] == "re-encode"
        and payload["output"] == f"output/{OUT_BUILD_TRIM_SILENT}"
        and payload["clips"][0]["source_out_frame"] == 10
        and duration is not None
        and 2.1 <= duration <= 2.7
        and payload.get("build_id") == "build_5"
    ), json.dumps(payload)


# ---------------------------------------------------------------------------
# list / get / delete
# ---------------------------------------------------------------------------


def test_list_projects(call) -> None:
    payload = call("list_timeline_projects", {})
    entry = next(
        (item for item in payload["projects"] if item["name"] == PROJECT_NAME),
        None,
    )
    assert (
        entry is not None
        and entry["clip_count"] == 6
        and entry["build_count"] == 5
        and payload["count"] == len(payload["projects"])
    ), json.dumps(entry)


def test_get_project_records(call) -> None:
    payload = call("get_timeline_project", {"name": PROJECT_NAME})
    clips = {clip["id"]: clip for clip in payload["clips"]}
    builds = payload["builds"]
    assert (
        clips.get("clip_1", {}).get("label") == "intro"
        and len(builds) == 5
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
        and builds[3]["id"] == "build_4"
        and builds[3]["method"] == "re-encode"
        and builds[3]["output"] == f"output/{OUT_BUILD_TRIMMED}"
        and builds[4]["id"] == "build_5"
        and builds[4]["method"] == "re-encode"
        and builds[4]["output"] == f"output/{OUT_BUILD_TRIM_SILENT}"
    ), json.dumps([b["id"] for b in builds])


def test_build_reprobes_missing_file(call_error, clips) -> None:
    # clip_3's file disappears after the clip was added: the build must
    # re-probe and fail with a clear per-clip message (D-021).
    clips["c"].unlink(missing_ok=True)
    text = call_error(
        "build_timeline", {"name": PROJECT_NAME, "clip_ids": ["clip_3"]}
    )
    assert "not an existing file" in text and "clip_3" in text, _first(text)


def test_delete_project_keeps_renders(call) -> None:
    payload = call("delete_timeline_project", {"name": PROJECT_NAME})
    gone = not (project.PROJECT_ROOT / "projects" / f"{PROJECT_NAME}.json").exists()
    listing = call("list_timeline_projects", {})
    names = [item["name"] for item in listing["projects"]]
    renders_kept = all(
        (project.OUTPUT_DIR / name).is_file() for name in PRODUCED_OUTPUTS
    )
    assert (
        payload["deleted"] is True
        and payload["clips_removed"] == 6
        and payload["builds_removed"] == 5
        and "kept" in payload["note"]
        and gone
        and PROJECT_NAME not in names
        and renders_kept
    ), json.dumps(payload)


def test_get_project_after_delete(call_error) -> None:
    text = call_error("get_timeline_project", {"name": PROJECT_NAME})
    assert "no timeline project" in text, _first(text)


# ---------------------------------------------------------------------------
# M5.4: duplicate clip_ids, source_out_frame bounds, requested durations
# ---------------------------------------------------------------------------


def test_build_rejects_duplicate_clip_ids(call, call_error, clips) -> None:
    call("create_timeline_project", {"name": "___tl_dup"})
    add = call(
        "add_timeline_clip", {"name": "___tl_dup", "path": FIXTURE_A_POSIX}
    )
    clip_id = add["clip"]["id"]
    text = call_error(
        "build_timeline",
        {"name": "___tl_dup", "clip_ids": [clip_id, clip_id]},
    )
    assert "duplicates" in text, _first(text)


def test_add_rejects_out_beyond_duration(call, call_error, clips) -> None:
    call("create_timeline_project", {"name": "___tl_fix2"})
    text = call_error(
        "add_timeline_clip",
        {
            "name": "___tl_fix2",
            "path": FIXTURE_A_POSIX,
            # Fixture A is 2 s @ 25 fps, so the exclusive end is at most 50.
            "source_out_frame": 60,
        },
    )
    assert "beyond the clip's duration" in text, _first(text)


def test_add_out_within_bounds(call, clips) -> None:
    add = call(
        "add_timeline_clip",
        {
            "name": "___tl_fix2",
            "path": FIXTURE_A_POSIX,
            "source_out_frame": 25,
        },
    )
    assert add["clip"]["source_out_frame"] == 25, json.dumps(add)


def test_build_single_trimmed_clip(call, clips) -> None:
    data = call("get_timeline_project", {"name": "___tl_fix2"})
    clip_id = data["clips"][0]["id"]
    payload = call(
        "build_timeline", {"name": "___tl_fix2", "clip_ids": [clip_id]}
    )
    duration = payload.get("output_duration_seconds")
    requested = payload["clips"][0].get("requested_duration_seconds")
    assert (
        payload["output"] == "output/___tl_fix2_timeline.mp4"
        and duration is not None
        and 0.9 <= duration <= 1.1
        and requested is not None
        and 0.9 <= requested <= 1.1
    ), json.dumps(payload)
    out = probe_mod.probe_media(
        project.OUTPUT_DIR / "___tl_fix2_timeline.mp4"
    )
    assert 0.9 <= out["format"]["duration_seconds"] <= 1.1, json.dumps(out)


def test_update_rejects_out_beyond_duration(call, call_error, clips) -> None:
    data = call("get_timeline_project", {"name": "___tl_fix2"})
    clip_id = data["clips"][0]["id"]
    text = call_error(
        "update_timeline_clip",
        {
            "name": "___tl_fix2",
            "clip_id": clip_id,
            "source_out_frame": 60,
        },
    )
    assert "beyond the clip's duration" in text, _first(text)
    data = call("get_timeline_project", {"name": "___tl_fix2"})
    assert data["clips"][0]["source_out_frame"] == 25, json.dumps(data)


def test_update_none_out_is_noop(call, clips) -> None:
    data = call("get_timeline_project", {"name": "___tl_fix2"})
    clip_id = data["clips"][0]["id"]
    payload = call(
        "update_timeline_clip",
        {
            "name": "___tl_fix2",
            "clip_id": clip_id,
            "source_out_frame": None,
        },
    )
    assert payload["clip"]["source_out_frame"] == 25, json.dumps(payload)


# ---------------------------------------------------------------------------
# build_timeline geometry
# ---------------------------------------------------------------------------


def _geom_project(call, clips):
    """Fresh project holding FIXTURE_A (320x240) then FIXTURE_B (640x480)."""
    call("create_timeline_project", {"name": "___tl_geom"})
    first = call(
        "add_timeline_clip", {"name": "___tl_geom", "path": FIXTURE_A_POSIX}
    )
    second = call(
        "add_timeline_clip", {"name": "___tl_geom", "path": FIXTURE_B_POSIX}
    )
    return [first["clip"]["id"], second["clip"]["id"]]


def test_build_geometry_fit(call, clips) -> None:
    clip_ids = _geom_project(call, clips)
    payload = call(
        "build_timeline",
        {
            "name": "___tl_geom",
            "clip_ids": clip_ids,
            "output_name": OUT_BUILD_GEOMETRY_FIT,
            "geometry": "fit",
        },
    )
    out = probe_mod.probe_media(project.OUTPUT_DIR / OUT_BUILD_GEOMETRY_FIT)
    video = out["video"][0]
    assert (
        payload["method"] == "re-encode"
        and payload["geometry"] == "fit"
        and video["width"] == 640
        and video["height"] == 480
    ), json.dumps(payload)


def test_build_geometry_max(call, clips) -> None:
    # Reuse the project from test_build_geometry_fit; its clips persist.
    data = call("get_timeline_project", {"name": "___tl_geom"})
    clip_ids = [clip["id"] for clip in data["clips"]]
    payload = call(
        "build_timeline",
        {
            "name": "___tl_geom",
            "clip_ids": clip_ids,
            "output_name": OUT_BUILD_GEOMETRY_MAX,
            "geometry": "max",
        },
    )
    out = probe_mod.probe_media(project.OUTPUT_DIR / OUT_BUILD_GEOMETRY_MAX)
    video = out["video"][0]
    assert (
        payload["method"] == "re-encode"
        and payload["geometry"] == "max"
        and video["width"] == 640
        and video["height"] == 480
    ), json.dumps(payload)


def test_build_geometry_invalid(call, call_error, clips) -> None:
    data = call("get_timeline_project", {"name": "___tl_geom"})
    clip_ids = [clip["id"] for clip in data["clips"]]
    text = call_error(
        "build_timeline",
        {
            "name": "___tl_geom",
            "clip_ids": clip_ids,
            "output_name": "___tl_geom_bad.mp4",
            "geometry": "stretch",
        },
    )
    assert "geometry must be" in text, _first(text)


# ---------------------------------------------------------------------------
# parallel tracks: add / move / kind validation
# ---------------------------------------------------------------------------


def test_add_timeline_track_invalid_kind(call_error, clips) -> None:
    text = call_error(
        "add_timeline_track", {"name": "___tl_proj", "kind": "subtitle"}
    )
    assert "track kind must be" in text, _first(text)


def test_move_clip_between_tracks(call, call_error, clips) -> None:
    # Fresh project: A on track_1 from frame 0, B on track_1 from frame 50.
    # Move B to a new video track at frame 0 (overlapping A is fine across
    # tracks), then moving A onto that track at frame 0 must be rejected
    # as an overlap and leave the document untouched.
    call("create_timeline_project", {"name": "___tl_move"})
    clip_a = call(
        "add_timeline_clip", {"name": "___tl_move", "path": FIXTURE_A_POSIX}
    )
    clip_b = call(
        "add_timeline_clip",
        {
            "name": "___tl_move",
            "path": FIXTURE_B_POSIX,
            "start_frame": 50,
        },
    )
    track = call(
        "add_timeline_track", {"name": "___tl_move", "kind": "video"}
    )
    track_id = track["track"]["id"]
    assert track_id == "track_3", json.dumps(track)
    moved = call(
        "update_timeline_clip",
        {
            "name": "___tl_move",
            "clip_id": clip_b["clip"]["id"],
            "track": track_id,
            "start_frame": 0,
        },
    )
    assert (
        moved["clip"]["track"] == track_id
        and moved["clip"]["start_frame"] == 0
    ), json.dumps(moved)
    text = call_error(
        "update_timeline_clip",
        {
            "name": "___tl_move",
            "clip_id": clip_a["clip"]["id"],
            "track": track_id,
            "start_frame": 0,
        },
    )
    assert "overlap" in text, _first(text)
    data = call("get_timeline_project", {"name": "___tl_move"})
    by_id = {clip["id"]: clip for clip in data["clips"]}
    assert by_id[clip_a["clip"]["id"]]["track"] == "track_1", json.dumps(data)
