"""Timeline projects (M5.2): tracks + clips stored as JSON documents.

A timeline project is a placement plan under ``projects/<name>.json``
(DECISIONS.md D-021/D-022), never a copy of the media. It records:

* **tracks** — ordered placement lanes, either ``video`` or ``audio``
  (D-022). Every project starts with the default pair ``track_1`` (video)
  and ``track_2`` (audio); more can be added with ``add_track``;
* **clips** — references to existing media files (footage, resources, or
  earlier renders under ``output/``, resolved via
  ``project.resolve_chain_input``, D-020) placed on a track at an integer
  frame offset on the project's grid, optionally trimmed in the source's own
  frames (``source_in_frame``/``source_out_frame``; see :mod:`.timing`, D-027)
  and carrying a playback ``volume``. A clip with a ``transition`` overlaps the
  clip before it by that many frames, the only overlap allowed on a track. A
  ``layout`` places it in part of the frame (:mod:`.layout`), and a still image
  has its length in ``duration_frames`` instead of a source trim. Each clip keeps a probe snapshot taken
  when it was added; builds re-probe the files to detect changes; and
* **titles** — optional; text shown on top of all clips (:mod:`.titles`); and
* **builds** — a history of renders produced from the project, each
  recording the clip ids used, the output path, and the join method.

Format version 2 adds tracks and placement on top of the v1 flat clip list.
``load_project`` migrates v1 documents automatically and writes them back:
clips are placed sequentially on the default video track using their probed
durations converted to project frames. Corrupt documents are never silently
replaced.

This module is pure data + validation: it never imports from ``tools/**``
(the tool layer wraps every :class:`TimelineError` into ``ToolError``,
D-004) and never invokes FFmpeg except through ``media.probe`` for clip
snapshots. Writes are atomic (temp file + ``os.replace``) and guarded by a
process-wide lock, following the durability rules of D-018.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import layout as layouts
from . import project, timing, titles, transitions
from .media import ffmpeg as runner
from .media import probe as probe_mod

# Bump only with a migration path; load_project migrates v1 documents and
# rejects other versions. v2 adds tracks and clip placement (D-022).
TIMELINE_FORMAT_VERSION = 2

# The only track kinds the schema supports (D-022).
TRACK_KINDS = ("video", "audio")

# One frame is no transition, and the renderer needs the second one to tell a
# transition from rounding.
MIN_TRANSITION_FRAMES = 2

# How long a still image stays on screen by default.
_IMAGE_SECONDS = 5

# Frame rate assumed for v1 documents that do not record one; every clip
# keeps its own probed fps, so this only affects the project-level default.
_DEFAULT_FPS = 25.0

# Guards read-modify-write cycles on project documents (create/add/build/
# delete). The MCP server is single-process, so one RLock is enough; it is
# re-entrant because helpers call each other under the lock.
_lock = threading.RLock()


class TimelineError(Exception):
    """An anticipated timeline failure (D-004).

    The tool layer catches this and re-raises it as ``ToolError`` so clients
    get an actionable message. The core never raises ``ToolError`` itself.
    """


# ---------------------------------------------------------------------------
# project files
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _projects_dir() -> Path:
    """``projects/`` under the project root, read at call time.

    Kept as a function (not a module constant) so the directory always tracks
    ``project.PROJECT_ROOT`` and tests can swap the root if they ever need
    to isolate project documents.
    """
    return project.PROJECT_ROOT / "projects"


def ensure_projects_dir() -> Path:
    """Create ``projects/`` if missing and return it."""
    directory = _projects_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def validate_project_name(raw: str) -> str:
    """Validate a bare project name and return it stripped.

    Same rules as output names (D-003, D-005): no separators, no traversal,
    no drive letters, no null bytes. Project names become file names under
    ``projects/``, so they must stay bare.
    """
    if raw is None:
        raise TimelineError("project name must not be empty")
    name = raw.strip()
    if not name or name in (".", ".."):
        raise TimelineError("project name must not be empty")
    if "\x00" in name:
        raise TimelineError("project name contains a null byte")
    if any(sep in name for sep in ("/", "\\")):
        raise TimelineError(f"project name must be a bare name, got {raw!r}")
    if os.path.isabs(name) or (
        len(name) >= 2 and name[0].isalpha() and name[1] == ":"
    ):
        raise TimelineError(
            f"project name must not contain a drive or root, got {raw!r}"
        )
    return name


def project_path(name: str) -> Path:
    """Resolved ``projects/<name>.json`` with a containment check.

    The name is validated first; the resolved path must stay inside
    ``projects/`` (defense in depth — bare names cannot escape, but the
    check also catches junction tricks at the directory level).
    """
    name = validate_project_name(name)
    directory = _projects_dir().resolve()
    candidate = directory / f"{name}.json"
    try:
        resolved = candidate.resolve()
    except OSError as exc:  # invalid characters, resolution loop, ...
        raise TimelineError(f"cannot resolve project path {name!r}: {exc}") from exc
    if not resolved.is_relative_to(directory):
        raise TimelineError(f"project path escapes projects/: {name!r}")
    return resolved


# ---------------------------------------------------------------------------
# document schema (v2)
# ---------------------------------------------------------------------------


def _default_tracks() -> list[dict[str, Any]]:
    """The two tracks every new project gets (D-022)."""
    return [
        {"id": "track_1", "kind": "video", "label": None},
        {"id": "track_2", "kind": "audio", "label": None},
    ]


def _empty_project(name: str) -> dict[str, Any]:
    now = _now()
    return {
        "version": TIMELINE_FORMAT_VERSION,
        "name": name,
        "fps": _DEFAULT_FPS,
        "created_at": now,
        "updated_at": now,
        "tracks": _default_tracks(),
        "clips": [],
        "builds": [],
        "id_counters": {"clip": 0, "track": 2, "build": 0},
    }


def _validate_document(data: Any, *, expected_name: str | None = None) -> None:
    """Reject malformed documents with a clear message (never guess).

    Load-time gate only: shape and identity checks. Deeper placement
    validation lives in :func:`validate_document`, which the build gate runs
    before rendering.
    """
    if not isinstance(data, dict):
        raise TimelineError("project document must be a JSON object")
    if data.get("version") != TIMELINE_FORMAT_VERSION:
        raise TimelineError(
            f"unsupported project format version {data.get('version')!r} "
            f"(expected {TIMELINE_FORMAT_VERSION})"
        )
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise TimelineError("project document has no valid name")
    if expected_name is not None and name != expected_name:
        raise TimelineError(
            f"project document name {name!r} does not match the file {expected_name!r}"
        )
    for key in ("tracks", "clips", "builds", "titles"):
        # Projects made before titles existed do not have the field.
        if not isinstance(data.get(key, [] if key == "titles" else None), list):
            raise TimelineError(f"project document field {key!r} must be a list")


def _max_id_suffix(items: list[Any], prefix: str) -> int:
    """Highest ``<prefix>_<n>`` suffix found among *items* (0 if none)."""
    highest = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id.startswith(f"{prefix}_"):
            suffix = item_id[len(prefix) + 1:]
            if suffix.isdigit():
                highest = max(highest, int(suffix))
    return highest


def _allocate_id(data: dict[str, Any], prefix: str, items_key: str) -> str:
    """Next free ``<prefix>_<n>`` id from the document's counters.

    Counters are monotonically increasing: ids are never reused after
    deletion (D-021). A missing or corrupt counter falls back to the highest
    id suffix present in the list, so hand-edited documents keep working.
    """
    counters = data.get("id_counters")
    if not isinstance(counters, dict):
        counters = {}
        data["id_counters"] = counters
    current = counters.get(prefix)
    if not isinstance(current, int) or isinstance(current, bool) or current < 0:
        current = _max_id_suffix(data.get(items_key) or [], prefix)
    counters[prefix] = current + 1
    return f"{prefix}_{current + 1}"


# ---------------------------------------------------------------------------
# clip geometry
# ---------------------------------------------------------------------------


def _has_video(clip: dict[str, Any]) -> bool:
    return clip.get("width") is not None or clip.get("video_codec") is not None


def _has_audio(clip: dict[str, Any]) -> bool:
    return clip.get("audio_codec") is not None


def _is_image(summary: dict[str, Any]) -> bool:
    """True for a still image. FFmpeg calls PNG files "png_pipe", and so on."""
    container = summary["format"].get("container") or ""
    return container == "image2" or container.endswith("_pipe")


def _media_snapshot(summary: dict[str, Any]) -> dict[str, Any]:
    """The probe fields a clip stores, taken from a probe *summary*."""
    video = summary["video"][0] if summary["video"] else {}
    audio = summary["audio"][0] if summary["audio"] else {}
    return {
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": video.get("fps"),
        "fps_rational": video.get("fps_rational"),
        "video_codec": video.get("codec"),
        "pix_fmt": video.get("pix_fmt"),
        "audio_codec": audio.get("codec"),
        "audio_channels": audio.get("channels"),
        "audio_sample_rate_hz": audio.get("sample_rate_hz"),
        "duration_seconds": summary["format"].get("duration_seconds"),
    }


def clip_source_range(
    clip: dict[str, Any], summary: dict[str, Any] | None = None
) -> timing.SourceRange:
    """Validate *clip*'s source trim and return the selection in seconds.

    Checks against the stored snapshot, or against a fresh probe *summary*
    when given (builds: the file on disk is the truth, D-021). Raises
    TimelineError naming the clip.
    """
    media = clip if summary is None else _media_snapshot(summary)
    try:
        return timing.resolve_source_range(
            audio_only=_has_audio(media) and not _has_video(media),
            fps=media.get("fps"),
            fps_rational=media.get("fps_rational"),
            duration_seconds=media.get("duration_seconds"),
            source_in=clip.get("source_in_frame"),
            source_out=clip.get("source_out_frame"),
        )
    except timing.TimingError as exc:
        raise TimelineError(f"clip {clip.get('id')!r}: {exc}") from exc


def clip_length_timeline_frames(clip: dict[str, Any], project_fps: Any) -> int | None:
    """Length of *clip* in project (timeline) frames, or None when unknown.

    Raises TimelineError when the source trim or its metadata is invalid.
    """
    if "duration_frames" in clip:
        frames = clip["duration_frames"]
        if not isinstance(frames, int) or isinstance(frames, bool) or frames < 1:
            raise TimelineError(
                f"clip {clip.get('id')!r} has invalid duration_frames {frames!r}"
            )
        if clip.get("source_in_frame") or clip.get("source_out_frame") is not None:
            raise TimelineError(
                f"clip {clip.get('id')!r} is a still image and cannot take a "
                f"source trim; use duration_frames"
            )
        return frames
    length = clip_source_range(clip).length
    if length is None:
        return None
    try:
        return timing.timeline_frames(length, project_fps)
    except timing.TimingError as exc:
        raise TimelineError(str(exc)) from exc


def find_track(data: dict[str, Any], track_id: str) -> dict[str, Any] | None:
    """Return the track with *track_id* from a loaded document, else None."""
    for track in data.get("tracks") or []:
        if isinstance(track, dict) and track.get("id") == track_id:
            return track
    return None


def _first_track_of_kind(data: dict[str, Any], kind: str) -> dict[str, Any] | None:
    for track in data.get("tracks") or []:
        if isinstance(track, dict) and track.get("kind") == kind:
            return track
    return None


def _clips_on_track(data: dict[str, Any], track_id: str) -> list[dict[str, Any]]:
    return [
        clip
        for clip in data.get("clips") or []
        if isinstance(clip, dict) and clip.get("track") == track_id
    ]


def _track_end_frame(data: dict[str, Any], track_id: str) -> int | None:
    """First free timeline frame on *track_id*, or None when a clip has
    unknown length.

    A None result means the default start cannot be computed; callers must
    then require an explicit ``start_frame`` instead of guessing. A clip with
    invalid timing raises TimelineError.
    """
    end = 0
    clips = _clips_on_track(data, track_id)
    if not clips:
        return 0
    for clip in clips:
        length = clip_length_timeline_frames(clip, data.get("fps"))
        if length is None:
            return None
        start = clip.get("start_frame")
        if not isinstance(start, int) or isinstance(start, bool) or start < 0:
            raise TimelineError(
                f"clip {clip.get('id')!r} has invalid start_frame {start!r}"
            )
        end = max(end, start + length)
    return end


def _clip_span(clip: dict[str, Any], project_fps: Any) -> tuple[int, int] | None:
    """Timeline ``(start, end)`` of *clip*, or None when unknown or invalid."""
    start = clip.get("start_frame")
    if not isinstance(start, int) or isinstance(start, bool) or start < 0:
        return None
    try:
        length = clip_length_timeline_frames(clip, project_fps)
    except TimelineError:
        return None
    return None if length is None else (start, start + length)


def transition_frames(clip: dict[str, Any]) -> int:
    """Frames *clip* shares with the clip before it, 0 without a transition."""
    transition = clip.get("transition")
    frames = transition.get("duration_frames") if isinstance(transition, dict) else 0
    return frames if isinstance(frames, int) and not isinstance(frames, bool) else 0


def _transition_errors(data: dict[str, Any], track_id: str) -> list[str]:
    """Problems with the transitions between the clips on one track.

    A transition is stored on the incoming clip, which must start exactly
    ``duration_frames`` before the end of the clip it follows.
    """
    track = find_track(data, track_id) or {}
    clips = _clips_on_track(data, track_id)
    spans = {id(clip): _clip_span(clip, data.get("fps")) for clip in clips}
    errors: list[str] = []
    for clip in clips:
        transition = clip.get("transition")
        if transition is None:
            continue
        label = f"clip {clip.get('id')!r}"
        frames = transition_frames(clip)
        if not isinstance(transition, dict) or frames < MIN_TRANSITION_FRAMES:
            errors.append(f"{label} has an invalid transition {transition!r}")
            continue
        try:
            transitions.resolve(transition.get("type"), transition.get("direction"))
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
            continue
        if track.get("kind") == "audio" and transition["type"] != "fade":
            errors.append(f"{label}: clips on an audio track can only use 'fade'")
            continue
        span = spans[id(clip)]
        previous = None
        if span is not None:
            for other in clips:
                other_span = spans[id(other)]
                if (
                    other is not clip
                    and other_span is not None
                    and other_span[0] < span[0]
                    and other_span[1] == span[0] + frames
                ):
                    previous = other
        if span is None or previous is None:
            errors.append(
                f"{label} has a transition of {frames} frames, but no clip on "
                f"track {track_id!r} ends exactly {frames} frames after it "
                f"starts; remove the transition first with "
                f"set_timeline_transition (transition='none')"
            )
            continue
        previous_span = spans[id(previous)]
        room = previous_span[1] - previous_span[0] - transition_frames(previous)
        if frames > room or frames > span[1] - span[0]:
            errors.append(
                f"{label}: a transition of {frames} frames does not fit; "
                f"clip {previous.get('id')!r} has {room} frames available and "
                f"{label} has {span[1] - span[0]}"
            )
    return errors


def _overlap_is_transition(
    clip: dict[str, Any], span: tuple[int, int],
    other: dict[str, Any], other_span: tuple[int, int],
) -> bool:
    """True when two overlapping clips overlap by exactly a transition."""
    if span[0] > other_span[0]:
        clip, span, other, other_span = other, other_span, clip, span
    frames = transition_frames(other)
    return frames > 0 and span[0] < other_span[0] and span[1] == other_span[0] + frames


def _check_optional_frame(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise TimelineError(f"{field} must be an integer >= 0, got {value!r}")
    return value


def _validate_clip_placement(
    data: dict[str, Any], clip: dict[str, Any], *, exclude_id: str | None = None
) -> None:
    """Validate one clip's placement against the document (atomic updates).

    Raises TimelineError when the clip references an unknown track, when its
    streams do not match the track kind, when its source trim is invalid
    (:func:`clip_source_range`), or when it would overlap another clip with a
    known length on the same track. Other clips whose length is unknown or
    invalid are skipped in the overlap check, so one bad legacy clip cannot
    block repairing another (the deep validator reports them).
    """
    clip_id = clip.get("id")
    track_id = clip.get("track")
    track = find_track(data, track_id) if isinstance(track_id, str) else None
    if track is None:
        raise TimelineError(
            f"clip {clip_id!r} references unknown track {track_id!r} "
            f"(see get_timeline_project)"
        )
    if track["kind"] == "video" and not _has_video(clip):
        raise TimelineError(
            f"clip {clip_id!r} cannot sit on video track {track_id!r}: "
            f"it has no video stream"
        )
    if track["kind"] == "audio" and not _has_audio(clip):
        raise TimelineError(
            f"clip {clip_id!r} cannot sit on audio track {track_id!r}: "
            f"it has no audio stream"
        )
    length = clip_length_timeline_frames(clip, data.get("fps"))
    start = clip.get("start_frame")
    if not isinstance(start, int) or isinstance(start, bool) or start < 0:
        raise TimelineError(f"clip {clip_id!r} has invalid start_frame {start!r}")
    if length is None:
        return  # unknown duration: overlap checks are skipped
    for other in _clips_on_track(data, track_id):
        if exclude_id is not None and other.get("id") == exclude_id:
            continue
        try:
            other_length = clip_length_timeline_frames(other, data.get("fps"))
        except TimelineError:
            continue
        if other_length is None:
            continue
        other_start = other.get("start_frame")
        if not isinstance(other_start, int) or isinstance(other_start, bool):
            continue
        if start < other_start + other_length and other_start < start + length:
            if _overlap_is_transition(
                clip, (start, start + length),
                other, (other_start, other_start + other_length),
            ):
                continue
            raise TimelineError(
                f"clip {clip_id!r} would overlap clip {other.get('id')!r} on "
                f"track {track_id!r}: [{start}, {start + length}) intersects "
                f"[{other_start}, {other_start + other_length})"
            )


def validate_document(
    data: Any, *, check_media: bool = False
) -> tuple[list[str], list[str]]:
    """Deep validation of a loaded project document (D-022).

    Returns ``(errors, warnings)``: errors make the document invalid (builds
    refuse to run), warnings flag things a human should look at (unknown clip
    durations, which skip overlap checks). With *check_media*, every clip
    path is also resolved against the project tree
    (``project.resolve_chain_input``), so a clip whose file has disappeared
    is reported instead of failing mid-render.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(data, dict):
        return (["project document must be a JSON object"], warnings)
    if data.get("version") != TIMELINE_FORMAT_VERSION:
        errors.append(
            f"unsupported project format version {data.get('version')!r} "
            f"(expected {TIMELINE_FORMAT_VERSION})"
        )
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append("project document has no valid name")
    fps = data.get("fps")
    try:
        timing.positive_fraction(fps, "project fps")
        fps_ok = True
    except timing.TimingError as exc:
        errors.append(str(exc))
        fps_ok = False

    tracks = data.get("tracks")
    if not isinstance(tracks, list):
        errors.append("project document field 'tracks' must be a list")
        tracks = []
    track_ids: set[str] = set()
    kind_by_track: dict[str, str] = {}
    for track in tracks:
        if not isinstance(track, dict):
            errors.append("track entry is not a JSON object")
            continue
        track_id = track.get("id")
        if not isinstance(track_id, str) or not track_id:
            errors.append("track entry has no usable 'id'")
            continue
        if track_id in track_ids:
            errors.append(f"duplicate track id {track_id!r}")
        track_ids.add(track_id)
        kind = track.get("kind")
        if kind not in TRACK_KINDS:
            errors.append(
                f"track {track_id!r} has invalid kind {kind!r} "
                f"(expected one of {list(TRACK_KINDS)})"
            )
        else:
            kind_by_track[track_id] = kind

    for title in data.get("titles") or []:
        problem = titles.check(title)
        if problem:
            title_id = title.get("id") if isinstance(title, dict) else None
            errors.append(f"title {title_id!r}: {problem}")

    clips = data.get("clips")
    if not isinstance(clips, list):
        errors.append("project document field 'clips' must be a list")
        clips = []
    clip_ids: set[str] = set()
    placed: dict[str, list[dict[str, Any]]] = {}
    for clip in clips:
        if not isinstance(clip, dict):
            errors.append("clip entry is not a JSON object")
            continue
        clip_id = clip.get("id")
        if not isinstance(clip_id, str) or not clip_id:
            errors.append("clip entry has no usable 'id'")
            continue
        if clip_id in clip_ids:
            errors.append(f"duplicate clip id {clip_id!r}")
        clip_ids.add(clip_id)
        path = clip.get("path")
        if not isinstance(path, str) or not path:
            errors.append(f"clip {clip_id!r} has no usable 'path'")
        track_id = clip.get("track")
        if not isinstance(track_id, str) or not track_id:
            errors.append(f"clip {clip_id!r} has no usable 'track'")
            continue
        if track_id not in track_ids:
            errors.append(
                f"clip {clip_id!r} references unknown track {track_id!r}"
            )
            continue
        start = clip.get("start_frame")
        start_ok = (
            isinstance(start, int) and not isinstance(start, bool) and start >= 0
        )
        if not start_ok:
            errors.append(
                f"clip {clip_id!r} has invalid start_frame {start!r} "
                f"(expected an integer >= 0)"
            )
        volume = clip.get("volume")
        if (
            not isinstance(volume, (int, float))
            or isinstance(volume, bool)
            or volume < 0
        ):
            errors.append(
                f"clip {clip_id!r} has invalid volume {volume!r} "
                f"(expected a number >= 0)"
            )
        kind = kind_by_track.get(track_id)
        if kind == "video" and not _has_video(clip):
            errors.append(
                f"clip {clip_id!r} is on video track {track_id!r} but has no "
                f"video stream"
            )
        if kind == "audio" and not _has_audio(clip):
            errors.append(
                f"clip {clip_id!r} is on audio track {track_id!r} but has no "
                f"audio stream"
            )
        if clip.get("layout") is not None:
            problem = layouts.check(clip["layout"])
            if problem:
                errors.append(f"clip {clip_id!r}: {problem}")
        try:
            length = clip_length_timeline_frames(clip, fps if fps_ok else _DEFAULT_FPS)
        except TimelineError as exc:
            errors.append(str(exc))
            continue
        rational = clip.get("fps_rational")
        if rational is not None and timing.parse_rate(rational) is None:
            warnings.append(
                f"clip {clip_id!r}: fps_rational {rational!r} is invalid; using "
                f"the rounded fps {clip.get('fps')!r} instead"
            )
        if length is None:
            warnings.append(
                f"clip {clip_id!r}: duration unknown; overlap checks involving "
                f"it are skipped"
            )
        elif start_ok and fps_ok:
            placed.setdefault(track_id, []).append(
                {"id": clip_id, "start": start, "length": length, "clip": clip}
            )

    for track_id, entries in placed.items():
        entries.sort(key=lambda entry: entry["start"])
        for index, entry in enumerate(entries):
            entry_end = entry["start"] + entry["length"]
            for other in entries[index + 1:]:
                if other["start"] >= entry_end:
                    break  # sorted by start: later clips cannot overlap this one
                if _overlap_is_transition(
                    entry["clip"], (entry["start"], entry_end),
                    other["clip"],
                    (other["start"], other["start"] + other["length"]),
                ):
                    continue
                errors.append(
                    f"clips {entry['id']!r} and {other['id']!r} overlap on "
                    f"track {track_id!r}: [{entry['start']}, {entry_end}) "
                    f"intersects [{other['start']}, "
                    f"{other['start'] + other['length']})"
                )

    for track_id in sorted(track_ids):
        errors.extend(_transition_errors(data, track_id))

    builds = data.get("builds")
    if not isinstance(builds, list):
        errors.append("project document field 'builds' must be a list")
    else:
        build_ids: set[str] = set()
        for build in builds:
            if not isinstance(build, dict):
                errors.append("build entry is not a JSON object")
                continue
            build_id = build.get("id")
            if not isinstance(build_id, str) or not build_id:
                errors.append("build entry has no usable 'id'")
                continue
            if build_id in build_ids:
                errors.append(f"duplicate build id {build_id!r}")
            build_ids.add(build_id)
            if not isinstance(build.get("clip_ids"), list):
                errors.append(f"build {build_id!r} has no 'clip_ids' list")

    counters = data.get("id_counters")
    if not isinstance(counters, dict):
        errors.append("project document has no 'id_counters' object")
    else:
        for key in ("clip", "track", "build"):
            value = counters.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                errors.append(
                    f"id_counters.{key} is invalid: {value!r} "
                    f"(expected an integer >= 0)"
                )

    if check_media:
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            clip_id = clip.get("id")
            path = clip.get("path")
            if not isinstance(clip_id, str) or not isinstance(path, str) or not path:
                continue
            try:
                project.resolve_chain_input(path)
            except project.PathSafetyError as exc:
                errors.append(f"clip {clip_id} ({path}): {exc}")
    return (errors, warnings)


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------


def _migrate_v1(data: dict[str, Any], *, expected_name: str) -> dict[str, Any]:
    """Convert a v1 document (flat clip list) into the v2 track format.

    Placement follows D-022: every clip lands on the default video track,
    back to back, using its length in project frames (D-027). Clips whose
    duration is unknown cannot be converted and are placed at the running
    cursor without advancing it (the deep validator warns about them). Clips
    with invalid timing raise TimelineError, leaving the v1 file untouched.
    """
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise TimelineError("project document has no valid name")
    if name != expected_name:
        raise TimelineError(
            f"project document name {name!r} does not match the file "
            f"{expected_name!r}"
        )
    clips = data.get("clips")
    if not isinstance(clips, list):
        raise TimelineError("project document field 'clips' must be a list")
    builds = data.get("builds", [])
    if not isinstance(builds, list):
        raise TimelineError("project document field 'builds' must be a list")

    tracks = _default_tracks()
    cursor = 0
    next_clip_num = _max_id_suffix(clips, "clip")
    migrated_clips: list[dict[str, Any]] = []
    for clip in clips:
        if not isinstance(clip, dict):
            raise TimelineError("clip entry is not a JSON object")
        clip_id = clip.get("id")
        if not isinstance(clip_id, str) or not clip_id:
            next_clip_num += 1
            clip["id"] = f"clip_{next_clip_num}"
        clip.setdefault("track", "track_1")
        clip.setdefault("start_frame", cursor)
        clip.setdefault("source_in_frame", 0)
        clip.setdefault("source_out_frame", None)
        clip.setdefault("volume", 1.0)
        length = clip_length_timeline_frames(clip, _DEFAULT_FPS)
        if length is not None:
            cursor += length
        migrated_clips.append(clip)

    return {
        "version": TIMELINE_FORMAT_VERSION,
        "name": name,
        "fps": _DEFAULT_FPS,
        "created_at": data.get("created_at") or _now(),
        "updated_at": data.get("updated_at") or _now(),
        "tracks": tracks,
        "clips": migrated_clips,
        "builds": builds,
        "id_counters": {
            "clip": _max_id_suffix(migrated_clips, "clip"),
            "track": _max_id_suffix(tracks, "track"),
            "build": _max_id_suffix(builds, "build"),
        },
    }


def load_project(name: str) -> dict[str, Any]:
    """Load and validate ``projects/<name>.json``.

    v1 documents are migrated to the v2 track format automatically and the
    migrated document is written back (without bumping ``updated_at``, so the
    migration is not mistaken for an edit). Raises TimelineError when the
    project does not exist or the document is unreadable/corrupt; a corrupt
    document is never silently replaced.
    """
    path = project_path(name)
    if not path.is_file():
        raise TimelineError(
            f"no timeline project named {name!r} "
            "(create it with create_timeline_project)"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TimelineError(f"project {name!r} is unreadable or corrupt: {exc}") from exc
    if isinstance(data, dict) and data.get("version") == 1:
        data = _migrate_v1(data, expected_name=validate_project_name(name))
        _atomic_write(data)
    _validate_document(data, expected_name=validate_project_name(name))
    return data


def _atomic_write(data: dict[str, Any]) -> None:
    """Write *data* to ``projects/<name>.json`` atomically (D-018)."""
    path = project_path(data["name"])
    directory = ensure_projects_dir()
    fd, tmp_name = tempfile.mkstemp(
        dir=str(directory), prefix=".timeline-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def save_project(data: dict[str, Any]) -> None:
    """Persist *data* atomically and bump ``updated_at``.

    Writes to a temp file in the same directory and then ``os.replace``s it
    over the target, so a crash mid-write can never leave a half-written
    project document (durability rule from D-018).
    """
    data["updated_at"] = _now()
    _atomic_write(data)


# ---------------------------------------------------------------------------
# tracks
# ---------------------------------------------------------------------------


def add_track(name: str, kind: str, label: str | None = None) -> dict[str, Any]:
    """Add a track of *kind* (``video`` or ``audio``) to project *name*.

    Returns the new track. Ids come from the document's counters and are
    never reused (D-021), so ``track_3`` and up are safe even after deletions.
    """
    name = validate_project_name(name)
    if kind not in TRACK_KINDS:
        raise TimelineError(
            f"track kind must be one of {list(TRACK_KINDS)}, got {kind!r}"
        )
    if label is not None:
        label = str(label).strip() or None
    with _lock:
        data = load_project(name)
        track = {
            "id": _allocate_id(data, "track", "tracks"),
            "kind": kind,
            "label": label,
        }
        data["tracks"].append(track)
        save_project(data)
    return track


# ---------------------------------------------------------------------------
# clips
# ---------------------------------------------------------------------------


def add_clip(
    name: str,
    raw_path: str,
    *,
    label: str | None = None,
    track: str | None = None,
    start_frame: int | None = None,
    source_in_frame: int | None = None,
    source_out_frame: int | None = None,
    volume: float | None = None,
    duration_frames: int | None = None,
) -> dict[str, Any]:
    """Add a clip referencing *raw_path* to project *name* and return it.

    Placement (M5.2, D-022): *track* selects the target track — an explicit
    id must exist, otherwise the first video track is used (audio-only media
    must name an audio track). *start_frame* is in project frames and defaults
    to the first free frame on the target track; *source_in_frame*
    (inclusive) and *source_out_frame* (exclusive, defaults to the end) trim
    the source in its own video frames, so audio-only media takes neither
    (D-027); *volume* is the clip's playback volume. A still image shows for
    *duration_frames* project frames (default: five seconds).

    The path resolves through ``project.resolve_chain_input`` (D-020), so
    footage, resources, and earlier renders under ``output/`` are all valid
    clips. Adding the same file twice is allowed (a track is a sequence, not
    a set). The project must exist; creation is a separate step so a typo in
    the name never creates a stray project.
    """
    name = validate_project_name(name)
    if label is not None:
        label = str(label).strip() or None
    start_frame = _check_optional_frame(start_frame, "start_frame")
    source_in_frame = _check_optional_frame(source_in_frame, "source_in_frame")
    source_out_frame = _check_optional_frame(source_out_frame, "source_out_frame")
    if volume is not None:
        try:
            volume = float(volume)
        except (TypeError, ValueError):
            raise TimelineError(f"volume must be a number, got {volume!r}") from None
        if volume < 0:
            raise TimelineError(f"volume must be >= 0, got {volume!r}")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise TimelineError("path must be a non-empty string")
    try:
        resolved = project.resolve_chain_input(raw_path)
    except project.PathSafetyError as exc:
        raise TimelineError(str(exc)) from exc
    with _lock:
        data = load_project(name)
        if track is not None:
            if not isinstance(track, str) or not track:
                raise TimelineError("track must be a non-empty string when given")
            target = find_track(data, track)
            if target is None:
                raise TimelineError(
                    f"unknown track {track!r} (see get_timeline_project)"
                )
        else:
            target = _first_track_of_kind(data, "video")
            if target is None:
                raise TimelineError(
                    "project has no video track; add one with add_timeline_track"
                )
        track_id = target["id"]
        try:
            summary = probe_mod.probe_media(resolved)
        except probe_mod.ProbeFormatError as exc:
            raise TimelineError(str(exc)) from exc
        except runner.FFmpegError as exc:
            raise TimelineError(runner.error_message(exc)) from exc
        video = summary["video"]
        audio = summary["audio"]
        rel = project.rel_of(resolved)
        if target["kind"] == "video":
            if len(video) != 1:
                hint = ""
                if not video and audio:
                    hint = (
                        " (audio-only media: add it to an audio track, "
                        "e.g. track='track_2')"
                    )
                raise TimelineError(
                    f"{rel} must have exactly one video stream, "
                    f"found {len(video)}{hint}"
                )
        elif not audio:
            raise TimelineError(
                f"{rel} has no audio stream; audio track {track_id!r} requires "
                f"at least one audio stream"
            )
        clip = {
            "id": _allocate_id(data, "clip", "clips"),
            "track": track_id,
            "start_frame": start_frame,
            "source_in_frame": source_in_frame if source_in_frame is not None else 0,
            "source_out_frame": source_out_frame,
            "volume": volume if volume is not None else 1.0,
            "label": label,
            "path": rel,
            **_media_snapshot(summary),
            "added_at": _now(),
        }
        if _is_image(summary):
            if duration_frames is None:
                try:
                    rate = timing.positive_fraction(data.get("fps"), "project fps")
                except timing.TimingError as exc:
                    raise TimelineError(str(exc)) from exc
                duration_frames = round(_IMAGE_SECONDS * rate)
            clip["duration_frames"] = duration_frames
        elif duration_frames is not None:
            raise TimelineError(
                f"duration_frames is only for still images; trim {rel} with "
                f"source_in_frame and source_out_frame"
            )
        if clip["start_frame"] is None:
            end = _track_end_frame(data, track_id)
            if end is None:
                raise TimelineError(
                    f"cannot compute a default start_frame: a clip on track "
                    f"{track_id!r} has an unknown duration; pass start_frame "
                    f"explicitly"
                )
            clip["start_frame"] = end
        _validate_clip_placement(data, clip)
        data["clips"].append(clip)
        save_project(data)
    return clip


def update_clip(
    name: str,
    clip_id: str,
    *,
    track: str | None = None,
    start_frame: int | None = None,
    source_in_frame: int | None = None,
    source_out_frame: int | None = None,
    volume: float | None = None,
    label: str | None = None,
    duration_frames: int | None = None,
) -> dict[str, Any]:
    """Apply placement changes to clip *clip_id* and return the updated clip.

    Every parameter is optional; ``None`` means "leave unchanged" (pass an
    empty string for *label* to clear it). The candidate placement is
    validated before anything is written, so a move that would overlap
    another clip or break track compatibility leaves the document untouched
    (atomic updates, D-022).
    """
    name = validate_project_name(name)
    changes: dict[str, Any] = {}
    if track is not None:
        if not isinstance(track, str) or not track:
            raise TimelineError("track must be a non-empty string when given")
        changes["track"] = track
    if start_frame is not None:
        changes["start_frame"] = _check_optional_frame(start_frame, "start_frame")
    if source_in_frame is not None:
        changes["source_in_frame"] = _check_optional_frame(
            source_in_frame, "source_in_frame"
        )
    if source_out_frame is not None:
        changes["source_out_frame"] = _check_optional_frame(
            source_out_frame, "source_out_frame"
        )
    if volume is not None:
        try:
            volume = float(volume)
        except (TypeError, ValueError):
            raise TimelineError(f"volume must be a number, got {volume!r}") from None
        if volume < 0:
            raise TimelineError(f"volume must be >= 0, got {volume!r}")
        changes["volume"] = volume
    if label is not None:
        changes["label"] = str(label).strip() or None
    with _lock:
        data = load_project(name)
        clip = find_clip(data, clip_id)
        if clip is None:
            raise TimelineError(
                f"clip {clip_id!r} is not in timeline project {name!r}"
            )
        if track is not None:
            if find_track(data, track) is None:
                raise TimelineError(
                    f"unknown track {track!r} (see get_timeline_project)"
                )
        if duration_frames is not None:
            if "duration_frames" not in clip:
                raise TimelineError(
                    f"clip {clip_id!r} is not a still image; trim it with "
                    f"source_in_frame and source_out_frame"
                )
            changes["duration_frames"] = duration_frames
        candidate = {**clip, **changes}
        # A change may not break a transition; ones already broken do not
        # block it.
        affected = {clip.get("track"), candidate["track"]}
        before = {e for t in affected for e in _transition_errors(data, t)}
        clip.update(changes)
        for track_id in affected:
            for error in _transition_errors(data, track_id):
                if error not in before:
                    raise TimelineError(error)
        _validate_clip_placement(data, clip, exclude_id=clip_id)
        save_project(data)
    return clip


def remove_clip(name: str, clip_id: str) -> dict[str, Any]:
    """Remove clip *clip_id* from project *name* and return it.

    The id is retired, never reused (D-021). Removing a clip does not touch
    media files or earlier builds (advisory principle, D-019). The clip after
    it loses its transition, and keeps its place.
    """
    name = validate_project_name(name)
    with _lock:
        data = load_project(name)
        clip = find_clip(data, clip_id)
        if clip is None:
            raise TimelineError(
                f"clip {clip_id!r} is not in timeline project {name!r}"
            )
        span = _clip_span(clip, data.get("fps"))
        for other in _clips_on_track(data, clip.get("track")):
            other_span = _clip_span(other, data.get("fps"))
            if (
                other is not clip and span is not None and other_span is not None
                and _overlap_is_transition(clip, span, other, other_span)
                and span[0] < other_span[0]
            ):
                other.pop("transition", None)
        data["clips"].remove(clip)
        save_project(data)
    return clip


def set_layout(
    name: str, clip_id: str, changes: dict[str, Any], *, reset: bool = False
) -> dict[str, Any]:
    """Place clip *clip_id* in part of the frame and return it.

    *changes* holds the fields of :mod:`.layout`; None leaves one unchanged.
    *reset* first removes the stored layout, so without changes the clip fills
    the frame again.
    """
    name = validate_project_name(name)
    changes = {key: value for key, value in changes.items() if value is not None}
    if not changes and not reset:
        raise TimelineError("give at least one setting to change, or reset=true")
    with _lock:
        data = load_project(name)
        clip = find_clip(data, clip_id)
        if clip is None:
            raise TimelineError(
                f"clip {clip_id!r} is not in timeline project {name!r}"
            )
        if (find_track(data, clip.get("track")) or {}).get("kind") != "video":
            raise TimelineError(
                f"clip {clip_id!r} is on an audio track, so it has no picture "
                f"to place"
            )
        if reset:
            clip.pop("layout", None)
        if changes:
            try:
                clip["layout"] = layouts.merge(clip.get("layout"), changes)
            except ValueError as exc:
                raise TimelineError(str(exc)) from exc
        save_project(data)
    return clip


def set_title(
    name: str, title_id: str | None, changes: dict[str, Any]
) -> dict[str, Any]:
    """Add a title, or change title *title_id*, and return it.

    *changes* holds the fields of :mod:`.titles`; None leaves one unchanged.
    """
    name = validate_project_name(name)
    with _lock:
        data = load_project(name)
        stored = data.setdefault("titles", [])
        if title_id is None:
            seconds = timing.positive_fraction(data.get("fps"), "project fps")
            current = {
                "id": _allocate_id(data, "title", "titles"),
                "start_frame": 0,
                "duration_frames": max(round(titles.SECONDS * seconds), 1),
                "style": "title",
            }
        else:
            current = _find_title(data, title_id)
        try:
            title = titles.merge(current, changes)
        except ValueError as exc:
            raise TimelineError(str(exc)) from exc
        if title_id is None:
            stored.append(title)
        else:
            stored[stored.index(current)] = title
        save_project(data)
    return title


def remove_title(name: str, title_id: str) -> dict[str, Any]:
    """Remove title *title_id* and return it. Its id is never reused."""
    name = validate_project_name(name)
    with _lock:
        data = load_project(name)
        title = _find_title(data, title_id)
        data["titles"].remove(title)
        save_project(data)
    return title


def _find_title(data: dict[str, Any], title_id: str) -> dict[str, Any]:
    for title in data.get("titles") or []:
        if isinstance(title, dict) and title.get("id") == title_id:
            return title
    raise TimelineError(
        f"title {title_id!r} is not in timeline project {data['name']!r}"
    )


def set_transition(
    name: str,
    clip_id: str,
    transition: str = "fade",
    *,
    direction: str = "left_to_right",
    duration_frames: int | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Set the transition into *clip_id* from the clip before it on its track.

    The clips must touch, or already have a transition. *clip_id* and every
    later clip on the track move earlier so that the two clips overlap by
    *duration_frames* (default: one second); ``"none"`` removes the transition
    and moves them back. Returns the clip and the clips that moved.
    """
    name = validate_project_name(name)
    remove = transition == "none"
    resolved_direction = None
    if not remove:
        try:
            _, resolved_direction = transitions.resolve(transition, direction)
        except ValueError as exc:
            raise TimelineError(f"{exc} (or 'none' to remove it)") from exc
    with _lock:
        data = load_project(name)
        fps = data.get("fps")
        clip = find_clip(data, clip_id)
        if clip is None:
            raise TimelineError(
                f"clip {clip_id!r} is not in timeline project {name!r}"
            )
        if duration_frames is None:
            try:
                rate = timing.positive_fraction(fps, "project fps")
            except timing.TimingError as exc:
                raise TimelineError(str(exc)) from exc
            duration_frames = max(MIN_TRANSITION_FRAMES, round(rate))
        if (
            not isinstance(duration_frames, int)
            or isinstance(duration_frames, bool)
            or duration_frames < MIN_TRANSITION_FRAMES
        ):
            raise TimelineError(
                f"duration_frames must be an integer >= {MIN_TRANSITION_FRAMES}, "
                f"got {duration_frames!r}"
            )
        track_id = clip["track"]
        on_track = _clips_on_track(data, track_id)
        span = _clip_span(clip, fps)
        if span is None:
            raise TimelineError(
                f"clip {clip_id!r} has an unknown length or invalid placement"
            )
        old_frames = transition_frames(clip)
        new_frames = 0 if remove else duration_frames
        if not remove:
            earlier = [
                (other_span[1], other_span[0], other)
                for other in on_track
                if (other_span := _clip_span(other, fps)) and other_span[0] < span[0]
            ]
            if not earlier:
                raise TimelineError(
                    f"clip {clip_id!r} has no clip before it on track "
                    f"{track_id!r}; set the transition on the second of two clips"
                )
            end, start, previous = max(earlier, key=lambda item: item[:2])
            gap = span[0] + old_frames - end
            if gap:
                raise TimelineError(
                    f"clip {clip_id!r} starts {gap} frames after the previous "
                    f"clip ends; a transition needs clips that touch (move it "
                    f"to start_frame {end} first)"
                )
            room = end - start - transition_frames(previous)
            if duration_frames > min(room, span[1] - span[0]):
                raise TimelineError(
                    f"a transition of {duration_frames} frames does not fit; "
                    f"clip {previous.get('id')!r} has {room} frames available "
                    f"and clip {clip_id!r} has {span[1] - span[0]}"
                )
        shift = old_frames - new_frames
        moved = []
        for other in on_track:
            start = other.get("start_frame")
            if shift and isinstance(start, int) and start >= span[0]:
                other["start_frame"] = start + shift
                moved.append({"id": other["id"], "start_frame": start + shift})
        if remove:
            clip.pop("transition", None)
        else:
            clip["transition"] = {
                "type": transition,
                "direction": resolved_direction,
                "duration_frames": duration_frames,
            }
        errors = _transition_errors(data, track_id)
        if errors and not remove:
            raise TimelineError("; ".join(errors))
        save_project(data)
    return clip, moved


def find_clip(data: dict[str, Any], clip_id: str) -> dict[str, Any] | None:
    """Return the clip with *clip_id* from a loaded project document, else None."""
    for clip in data.get("clips") or []:
        if clip.get("id") == clip_id:
            return clip
    return None


# ---------------------------------------------------------------------------
# builds
# ---------------------------------------------------------------------------


def record_build(
    name: str,
    clip_ids: list[str],
    out_path: Path,
    method: str,
    *,
    duration_seconds: float | None,
    size_bytes: int,
) -> dict[str, Any]:
    """Append a build record to project *name* and return it.

    Called by the build_timeline tool *after* the render succeeded; the
    record is history, not a gate — a failed append must never undo a render
    (advisory principle, D-019), so the tool treats a failure here as a
    warning in the result.
    """
    with _lock:
        data = load_project(name)
        build = {
            "id": _allocate_id(data, "build", "builds"),
            "output": project.rel_of(out_path),
            "clip_ids": list(clip_ids),
            "method": method,
            "duration_seconds": duration_seconds,
            "bytes": size_bytes,
            "built_at": _now(),
        }
        data["builds"].append(build)
        save_project(data)
    return build


# ---------------------------------------------------------------------------
# project lifecycle
# ---------------------------------------------------------------------------


def create_project(name: str) -> dict[str, Any]:
    """Create an empty project *name* and return its document.

    Refuses to overwrite an existing project (same never-clobber rule as
    outputs, D-003): an existing project file is a user artifact.
    """
    name = validate_project_name(name)
    with _lock:
        path = project_path(name)
        if path.exists():
            raise TimelineError(
                f"a timeline project named {name!r} already exists "
                "(not overwriting; use get_timeline_project or delete it first)"
            )
        data = _empty_project(name)
        save_project(data)
    return data


def list_projects() -> list[dict[str, Any]]:
    """Summaries of every project file in ``projects/``, sorted by name.

    Tolerant by design: a corrupt or unreadable document is reported as
    ``{name, error}`` instead of breaking the whole listing, so one bad file
    can never hide the others (advisory principle, D-019). v1 documents are
    migrated to v2 as a side effect of loading (D-022).
    """
    directory = _projects_dir()
    if not directory.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        stem = path.stem
        try:
            data = load_project(stem)
        except TimelineError as exc:
            entries.append({"name": stem, "error": str(exc)})
            continue
        entries.append(
            {
                "name": data["name"],
                "clip_count": len(data["clips"]),
                "build_count": len(data["builds"]),
                "created_at": data.get("created_at"),
                "updated_at": data.get("updated_at"),
            }
        )
    return entries


def delete_project(name: str) -> dict[str, Any]:
    """Delete the project document for *name* and return its last document.

    Only the JSON plan is removed: renders already produced live in
    ``output/`` and are kept (D-021). The caller gets the counts so the tool
    can report what was removed.
    """
    name = validate_project_name(name)
    with _lock:
        path = project_path(name)
        if not path.is_file():
            raise TimelineError(
                f"no timeline project named {name!r} "
                "(create it with create_timeline_project)"
            )
        data = load_project(name)
        path.unlink()
    return data
