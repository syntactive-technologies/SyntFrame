"""Timeline projects (M5.1): persistent clip sequences stored as JSON.

A timeline project is a small JSON document under ``projects/<name>.json``
(DECISIONS.md D-021) that records, in order of addition:

* **clips** — references to existing media files (footage, resources, or
  earlier renders under ``output/``, resolved via
  ``project.resolve_chain_input``, D-020) plus a probe snapshot taken when
  the clip was added; and
* **builds** — a history of renders produced from the project, each
  recording the clip ids used, the output path, and the join method.

The project JSON is a *plan*, not a copy: clips never move or duplicate the
media files. Building a timeline delegates to ``tools.common.run_concat``
(D-013) and renders into ``output/`` only, never overwriting (D-003).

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

from . import project
from .media import ffmpeg as runner
from .media import probe as probe_mod

# Bump only with a migration path; load_project rejects other versions.
TIMELINE_FORMAT_VERSION = 1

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
# document schema
# ---------------------------------------------------------------------------


def _empty_project(name: str) -> dict[str, Any]:
    now = _now()
    return {
        "version": TIMELINE_FORMAT_VERSION,
        "name": name,
        "created_at": now,
        "updated_at": now,
        "clips": [],
        "builds": [],
    }


def _validate_document(data: Any, *, expected_name: str | None = None) -> None:
    """Reject malformed documents with a clear message (never guess)."""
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
    for key in ("clips", "builds"):
        if not isinstance(data.get(key), list):
            raise TimelineError(f"project document field {key!r} must be a list")


def _next_id(items: list[dict[str, Any]], prefix: str) -> str:
    """Next free ``<prefix>_<n>`` id; ids are never reused after deletion."""
    highest = 0
    for item in items:
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id.startswith(f"{prefix}_"):
            suffix = item_id[len(prefix) + 1:]
            if suffix.isdigit():
                highest = max(highest, int(suffix))
    return f"{prefix}_{highest + 1}"


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------


def load_project(name: str) -> dict[str, Any]:
    """Load and validate ``projects/<name>.json``.

    Raises TimelineError when the project does not exist or the document is
    unreadable/corrupt; a corrupt document is never silently replaced.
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
    _validate_document(data, expected_name=validate_project_name(name))
    return data


def save_project(data: dict[str, Any]) -> None:
    """Persist *data* atomically and bump ``updated_at``.

    Writes to a temp file in the same directory and then ``os.replace``s it
    over the target, so a crash mid-write can never leave a half-written
    project document (durability rule from D-018).
    """
    data["updated_at"] = _now()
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


# ---------------------------------------------------------------------------
# clips
# ---------------------------------------------------------------------------


def _clip_from_probe(path: Path, label: str | None) -> dict[str, Any]:
    """Probe *path* and build the stored clip snapshot.

    Exactly one video stream is required (audio-only files cannot be part of
    a video timeline). The probe snapshot records what the clip looked like
    when added; builds re-probe the file to detect changes.
    """
    try:
        summary = probe_mod.probe_media(path)
    except probe_mod.ProbeFormatError as exc:
        raise TimelineError(str(exc)) from exc
    except runner.FFmpegError as exc:
        raise TimelineError(runner.error_message(exc)) from exc
    video = summary["video"]
    if len(video) != 1:
        raise TimelineError(
            f"{project.rel_of(path)} must have exactly one video stream, "
            f"found {len(video)} (audio-only files cannot be timeline clips)"
        )
    first = video[0]
    audio = summary["audio"][0] if summary["audio"] else None
    return {
        "label": label,
        "path": project.rel_of(path),
        "width": first["width"],
        "height": first["height"],
        "fps": first["fps"],
        "video_codec": first["codec"],
        "pix_fmt": first["pix_fmt"],
        "audio_codec": audio["codec"] if audio else None,
        "audio_channels": audio["channels"] if audio else None,
        "audio_sample_rate_hz": audio["sample_rate_hz"] if audio else None,
        "duration_seconds": summary["format"].get("duration_seconds"),
    }


def add_clip(name: str, raw_path: str, *, label: str | None = None) -> dict[str, Any]:
    """Append a clip referencing *raw_path* to project *name* and return it.

    The path resolves through ``project.resolve_chain_input`` (D-020), so
    footage, resources, and earlier renders under ``output/`` are all valid
    clips. Adding the same file twice is allowed (a clip list is a sequence,
    not a set). The project must exist; creation is a separate step so a
    typo in the name never creates a stray project.
    """
    name = validate_project_name(name)
    if label is not None:
        label = str(label).strip() or None
    try:
        resolved = project.resolve_chain_input(raw_path)
    except project.PathSafetyError as exc:
        raise TimelineError(str(exc)) from exc
    clip = _clip_from_probe(resolved, label)
    with _lock:
        data = load_project(name)
        clip["id"] = _next_id(data["clips"], "clip")
        clip["added_at"] = _now()
        data["clips"].append(clip)
        save_project(data)
    return clip


def find_clip(data: dict[str, Any], clip_id: str) -> dict[str, Any] | None:
    """Return the clip with *clip_id* from a loaded project document, else None."""
    for clip in data["clips"]:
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
            "id": _next_id(data["builds"], "build"),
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
    can never hide the others (advisory principle, D-019).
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