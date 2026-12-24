"""Timeline tools (M5.2): persistent, placed clip sequences (D-021, D-022).

Nine tools manage timeline projects and build them into renders:

* ``create_timeline_project`` — start a named project under ``projects/``
  with the two default tracks (D-022).
* ``add_timeline_clip`` — place a clip (footage, resource, or earlier
  render, D-020) on a track at a frame range, with a probe snapshot.
* ``update_timeline_clip`` / ``remove_timeline_clip`` — edit or drop a
  clip's placement; changes are validated before anything is written.
* ``add_timeline_track`` — add another video or audio track.
* ``build_timeline`` — validate the document, render the selected clips, in
  order, into ``output/`` using the shared ``run_concat`` join strategy
  (D-013), and record a build.
* ``list_timeline_projects`` / ``get_timeline_project`` /
  ``delete_timeline_project`` — project management.

Project JSON documents live under ``projects/``; renders go to ``output/``
only and are never overwritten (D-003). Anticipated failures surface as
``ToolError`` (D-004); the core module's ``TimelineError`` is wrapped here so
the tool contract stays uniform.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import project, timeline
from .common import (
    _probe_summary,
    _rel,
    _render_result,
    _resolve_output,
    run_concat,
)


def _resolve_clip_path(clip: dict[str, Any]) -> Path:
    """Resolve a stored clip path at build time; wrap path-safety errors.

    Clips store project-relative paths (D-020); rebuilding re-resolves them
    so a deleted or relocated media file fails with a clear per-clip message
    instead of an opaque FFmpeg error.
    """
    try:
        return project.resolve_chain_input(clip["path"])
    except project.PathSafetyError as exc:
        raise ToolError(f"clip {clip['id']} ({clip['path']}): {exc}") from exc


def register(server: MCPServer) -> None:
    """Register the timeline tools on *server* (called from create_server)."""

    @server.tool(
        name="create_timeline_project",
        title="Create timeline project",
        description=(
            "Create an empty timeline project named <name> under projects/"
            " (a JSON plan, not a copy of your media). The project starts "
            "with two default tracks: track_1 (video) and track_2 (audio) "
            "(D-022). Fails if the project already exists — existing "
            "projects are never overwritten. Add clips with "
            "add_timeline_clip, then render with build_timeline."
        ),
    )
    def create_timeline_project(name: str) -> dict[str, Any]:
        try:
            data = timeline.create_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "project": data["name"],
            "created_at": data["created_at"],
            "project_file": f"projects/{name}.json",
            "tracks": data["tracks"],
        }

    @server.tool(
        name="add_timeline_clip",
        title="Add timeline clip",
        description=(
            "Place a clip in timeline project <name>. <path> may be footage, "
            "a resource, or an earlier render under output/ (chained edits, "
            "D-020). Clips on the default video track (track_1) must contain "
            "exactly one video stream; audio-only media belongs on an audio "
            "track (pass track='track_2'). Placement (D-022): <track> picks "
            "the target track (default: the first video track); <start_frame> "
            "defaults to the first free frame on that track; "
            "<source_in_frame>/<source_out_frame> trim the source (out "
            "defaults to the end); <volume> is playback volume (default 1.0). "
            "The clip is stored as a reference plus a probe snapshot — the "
            "media file is not moved or copied. Adding the same file twice is "
            "allowed (a track is a sequence, not a set). Overlapping placements "
            "on the same track are rejected."
        ),
    )
    def add_timeline_clip(
        name: str,
        path: str,
        label: str | None = None,
        track: str | None = None,
        start_frame: int | None = None,
        source_in_frame: int | None = None,
        source_out_frame: int | None = None,
        volume: float | None = None,
    ) -> dict[str, Any]:
        try:
            clip = timeline.add_clip(
                name,
                path,
                label=label,
                track=track,
                start_frame=start_frame,
                source_in_frame=source_in_frame,
                source_out_frame=source_out_frame,
                volume=volume,
            )
            data = timeline.load_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {"project": name, "clip": clip, "clip_count": len(data["clips"])}

    @server.tool(
        name="update_timeline_clip",
        title="Update timeline clip",
        description=(
            "Change the placement of clip <clip_id> in timeline project "
            "<name>. Every parameter is optional; omitted parameters are left "
            "unchanged. <track> moves the clip to another track (video clips "
            "need a video track, audio clips an audio track); <start_frame>, "
            "<source_in_frame>, <source_out_frame> and <volume> adjust "
            "placement and playback; an empty <label> clears the label. The "
            "candidate placement is validated before anything is written, so a "
            "change that would overlap another clip or break track "
            "compatibility fails and leaves the document untouched (D-022)."
        ),
    )
    def update_timeline_clip(
        name: str,
        clip_id: str,
        track: str | None = None,
        start_frame: int | None = None,
        source_in_frame: int | None = None,
        source_out_frame: int | None = None,
        volume: float | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        try:
            clip = timeline.update_clip(
                name,
                clip_id,
                track=track,
                start_frame=start_frame,
                source_in_frame=source_in_frame,
                source_out_frame=source_out_frame,
                volume=volume,
                label=label,
            )
            data = timeline.load_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {"project": name, "clip": clip, "clip_count": len(data["clips"])}

    @server.tool(
        name="remove_timeline_clip",
        title="Remove timeline clip",
        description=(
            "Remove clip <clip_id> from timeline project <name>. The clip id "
            "is retired and never reused (D-021). Media files and earlier "
            "builds are untouched (D-019)."
        ),
    )
    def remove_timeline_clip(name: str, clip_id: str) -> dict[str, Any]:
        try:
            removed = timeline.remove_clip(name, clip_id)
            data = timeline.load_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "project": name,
            "clip_id": clip_id,
            "removed": True,
            "clip": removed,
            "clip_count": len(data["clips"]),
        }

    @server.tool(
        name="add_timeline_track",
        title="Add timeline track",
        description=(
            "Add a track to timeline project <name>. <kind> is 'video' or "
            "'audio' (D-022). New projects already have track_1 (video) and "
            "track_2 (audio); add more when you need parallel layers. Track "
            "ids are never reused (D-021)."
        ),
    )
    def add_timeline_track(name: str, kind: str, label: str | None = None) -> dict[str, Any]:
        try:
            track = timeline.add_track(name, kind, label=label)
            data = timeline.load_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {"project": name, "track": track, "track_count": len(data["tracks"])}

    @server.tool(
        name="build_timeline",
        title="Build timeline",
        description=(
            "Render timeline project <name> from the clips listed in "
            "<clip_ids>, in the given order, into output/ and record a build "
            "entry in the project. The document is validated first (D-022): "
            "placement errors (overlaps, unknown tracks, bad frame ranges) "
            "refuse the build with a structured error list; validation "
            "warnings are advisory and appear as 'validation_warnings' in the "
            "result. Uses the same join strategy as concatenate_videos "
            "(D-013): stream copy when every clip is codec/resolution/fps "
            "compatible, otherwise a normalizing re-encode with silent audio "
            "added to clips that have none. Clips carrying "
            "source_in_frame/source_out_frame are trimmed frame-accurately "
            "(which forces the re-encode path even when all clips are "
            "otherwise compatible). Each selected clip is re-probed "
            "at build time, so a clip whose file changed or disappeared fails "
            "with a clear message. The output file is never overwritten; "
            "<output_name> defaults to '<project>_timeline.mp4'."
        ),
    )
    def build_timeline(
        name: str, clip_ids: list[str], output_name: str | None = None
    ) -> dict[str, Any]:
        try:
            data = timeline.load_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        if not clip_ids:
            raise ToolError(
                "clip_ids must not be empty; add clips with add_timeline_clip first"
            )
        if len(set(clip_ids)) != len(clip_ids):
            raise ToolError(
                "clip_ids must not contain duplicates; list each clip once"
            )

        # Build pre-gate (D-022): a document with structural placement errors
        # must never reach FFmpeg. Media existence is *not* checked here —
        # every selected clip is re-probed below with a per-clip message, and
        # missing files for clips that are not being built must not block the
        # render.
        errors, warnings = timeline.validate_document(data)
        if errors:
            raise ToolError(
                f"timeline project {name!r} failed validation; refusing the "
                f"build ({len(errors)} error{'s' if len(errors) > 1 else ''}):\n- "
                + "\n- ".join(errors)
            )

        clips: list[dict[str, Any]] = []
        for clip_id in clip_ids:
            clip = timeline.find_clip(data, clip_id)
            if clip is None:
                raise ToolError(f"clip {clip_id!r} is not in timeline project {name!r}")
            clips.append(clip)

        # Re-probe every clip at build time (D-021): the stored snapshot is a
        # hint, the file on disk is the truth.
        paths: list[Path] = []
        summaries: list[dict[str, Any]] = []
        trims: list[tuple[float, float | None] | None] = []
        requested_durations: list[float | None] = []
        for clip in clips:
            path = _resolve_clip_path(clip)
            summary = _probe_summary(path)
            if len(summary["video"]) != 1:
                raise ToolError(
                    f"clip {clip['id']} ({_rel(path)}) must have exactly one "
                    f"video stream, found {len(summary['video'])}"
                )
            # A clip's stored source_in_frame/source_out_frame is applied
            # frame-accurately at build time; convert frames to seconds with
            # the freshly probed fps (the file on disk is the truth).
            source_in = clip.get("source_in_frame") or 0
            source_out = clip.get("source_out_frame")
            if source_in or source_out is not None:
                fps = summary["video"][0].get("fps")
                if not fps or fps <= 0:
                    raise ToolError(
                        f"clip {clip['id']} ({_rel(path)}) carries a source "
                        "trim but has no determinable fps; pre-trim the clip "
                        "with trim_video instead"
                    )
                # M5.4: a source_out_frame beyond the clip's duration is a
                # placement error, not a silent no-op. The fresh probe is the
                # disk truth; the stored snapshot is a hint (D-021).
                dur = summary["format"].get("duration_seconds")
                if dur is not None and dur > 0:
                    max_f = int(round(dur * fps))
                    if source_out is not None and source_out > max_f:
                        raise ToolError(
                            f"clip {clip['id']} ({_rel(path)}): "
                            f"source_out_frame {source_out} is beyond the "
                            f"clip's duration ({max_f} frames at {fps:g} fps; "
                            f"the last usable frame is {max_f})"
                        )
                trims.append(
                    (
                        source_in / fps,
                        (source_out / fps) if source_out is not None else None,
                    )
                )
                if source_out is not None:
                    requested_durations.append(
                        round(source_out / fps - source_in / fps, 6)
                    )
                else:
                    requested_durations.append(
                        dur - source_in / fps if dur is not None else None
                    )
            else:
                trims.append(None)
                requested_durations.append(
                    summary["format"].get("duration_seconds")
                )
            paths.append(path)
            summaries.append(summary)

        out_path = _resolve_output(output_name, default=f"{name}_timeline.mp4")
        method = run_concat(paths, summaries, out_path, trims)

        # _render_result registers the render lineage (advisory, D-019) and
        # best-effort probes the output duration; "input" is the first clip.
        result = _render_result(paths[0], out_path, sources=paths, tool="build_timeline")
        result["project"] = name
        result["method"] = method
        result["clip_ids"] = list(clip_ids)
        result["clips"] = [
            {
                "id": clip["id"],
                "path": clip["path"],
                "codec": clip.get("video_codec"),
                "resolution": f"{clip.get('width')}x{clip.get('height')}",
                "fps": clip.get("fps"),
                "has_audio": clip.get("audio_codec") is not None,
                "source_in_frame": clip.get("source_in_frame"),
                "source_out_frame": clip.get("source_out_frame"),
                "requested_duration_seconds": requested_durations[i],
            }
            for i, clip in enumerate(clips)
        ]
        # Validation warnings are advisory (D-019/D-022): the render ran, so
        # surface them in the result instead of failing.
        if warnings:
            result["validation_warnings"] = warnings

        # The render already succeeded; a project-record problem must not
        # fail the tool (advisory principle, D-019) — report it as a warning.
        try:
            build = timeline.record_build(
                name,
                clip_ids,
                out_path,
                method,
                duration_seconds=result.get("output_duration_seconds"),
                size_bytes=result["output_size_bytes"],
            )
            result["build_id"] = build["id"]
        except timeline.TimelineError as exc:
            result["build_warning"] = str(exc)
        return result

    @server.tool(
        name="list_timeline_projects",
        title="List timeline projects",
        description=(
            "List every timeline project under projects/ with clip/build "
            "counts. Corrupt project documents are reported per-entry "
            "instead of breaking the listing."
        ),
    )
    def list_timeline_projects() -> dict[str, Any]:
        projects = timeline.list_projects()
        return {"projects": projects, "count": len(projects)}

    @server.tool(
        name="get_timeline_project",
        title="Get timeline project",
        description=(
            "Return the full JSON document of timeline project <name>: tracks "
            "(D-022), clips with placement and probe snapshots, and build "
            "history."
        ),
    )
    def get_timeline_project(name: str) -> dict[str, Any]:
        try:
            return timeline.load_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(
        name="delete_timeline_project",
        title="Delete timeline project",
        description=(
            "Delete the JSON plan of timeline project <name>. Renders already "
            "produced live in output/ and are kept (D-021); only the project "
            "document is removed."
        ),
    )
    def delete_timeline_project(name: str) -> dict[str, Any]:
        try:
            data = timeline.delete_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "project": data["name"],
            "deleted": True,
            "clips_removed": len(data["clips"]),
            "builds_removed": len(data["builds"]),
            "note": "renders in output/ are kept",
        }
