"""Timeline tools (M5.2): persistent, placed clip sequences (D-021, D-022).

Thirteen tools manage timeline projects and build them into renders:

* ``create_timeline_project`` — start a named project under ``projects/``
  with the two default tracks (D-022).
* ``add_timeline_clip`` — place a clip (footage, resource, or earlier
  render, D-020) on a track at a frame range, with a probe snapshot.
* ``update_timeline_clip`` / ``remove_timeline_clip`` — edit or drop a
  clip's placement; changes are validated before anything is written.
* ``set_timeline_clip_layout`` — place a clip in part of the frame.
* ``set_timeline_transition`` — join two touching clips with a transition.
* ``set_timeline_title`` / ``remove_timeline_title`` — text on top of the clips.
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
from .captions import _check_color, _resolve_font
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
            "is in timeline frames (project fps, default 25) and defaults to "
            "the first free frame on that track. "
            "<source_in_frame> (inclusive) and <source_out_frame> (exclusive, "
            "defaults to the end) trim the source in the source video's own "
            "frames, not timeline frames; audio-only media cannot take a "
            "source trim. A still image (such as a PNG logo) shows for "
            "<duration_frames> timeline frames (default: five seconds). "
            "The source end is estimated from the probed "
            "duration. <volume> is playback volume (default 1.0). "
            "The clip is stored as a reference plus a probe snapshot — the "
            "media file is not moved or copied. Adding the same file twice is "
            "allowed (a track is a sequence, not a set). Overlapping placements "
            "on the same track are rejected; use set_timeline_transition to "
            "blend one clip into the next."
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
        duration_frames: int | None = None,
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
                duration_frames=duration_frames,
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
            "need a video track, audio clips an audio track); <start_frame> is "
            "in timeline frames (project fps), while <source_in_frame> "
            "(inclusive) and <source_out_frame> (exclusive) are in the source "
            "video's own frames and do not apply to audio-only clips; "
            "<duration_frames> sets how long a still image shows; "
            "<volume> sets playback volume; an empty <label> clears the label. The "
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
        duration_frames: int | None = None,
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
                duration_frames=duration_frames,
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
        name="set_timeline_clip_layout",
        title="Set timeline clip layout",
        description=(
            "Place clip <clip_id> in part of the frame, for picture-in-"
            "picture, split screens, or a logo; rendered by render_composite. "
            "Clips on later video tracks are drawn on top, and the area "
            "around a placed clip shows the tracks below. Sizes are fractions "
            "of the frame. <position>: top-left, top, top-right, left, center "
            "(default), right, bottom-left, bottom, bottom-right; or give "
            "<x> and <y>, the left and top edge from 0 to 1. <width> is "
            "0.01-1 (default 1, or 0.3 with a 0.02 margin when the clip first "
            "goes to a corner). <height> is optional: without it the clip "
            "keeps its shape. <margin> is the space to the frame edge, as a "
            "fraction of the frame width. <fit> applies with a height: "
            "'contain' (default) shows the whole clip, 'cover' fills the box "
            "and crops. <opacity> is 0-1. Omitted settings stay as they are; "
            "reset=true first goes back to the full frame. Example, split "
            "screen: position='left' and position='right' on two video "
            "tracks, both with width=0.5, height=1, fit='cover'."
        ),
    )
    def set_timeline_clip_layout(
        name: str,
        clip_id: str,
        position: str | None = None,
        x: float | None = None,
        y: float | None = None,
        width: float | None = None,
        height: float | None = None,
        margin: float | None = None,
        fit: str | None = None,
        opacity: float | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        try:
            clip = timeline.set_layout(
                name,
                clip_id,
                {
                    "position": position, "x": x, "y": y, "width": width,
                    "height": height, "margin": margin, "fit": fit,
                    "opacity": opacity,
                },
                reset=reset,
            )
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {"project": name, "clip": clip}

    @server.tool(
        name="set_timeline_transition",
        title="Set timeline transition",
        description=(
            "Join clip <clip_id> to the clip before it on the same track with "
            "a transition, rendered by render_composite. The two clips must "
            "touch. They then overlap for <duration_frames> timeline frames "
            "(default: one second), so <clip_id> and every later clip on that "
            "track move earlier; clips on other tracks do not move. "
            "<transition>: 'fade' (default), 'dissolve', 'fadeblack', "
            "'fadewhite', 'fadegrays', or 'wipe', 'slide', 'smooth', which "
            "take a <direction>: 'left_to_right' (default), 'right_to_left', "
            "'top_to_bottom', 'bottom_to_top'. The sound crossfades along. "
            "On an audio track only 'fade' is possible. Call it again to "
            "change the transition; 'none' removes it and moves the clips "
            "back. build_timeline does not render transitions."
        ),
    )
    def set_timeline_transition(
        name: str,
        clip_id: str,
        transition: str = "fade",
        direction: str = "left_to_right",
        duration_frames: int | None = None,
    ) -> dict[str, Any]:
        try:
            clip, moved = timeline.set_transition(
                name,
                clip_id,
                transition,
                direction=direction,
                duration_frames=duration_frames,
            )
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {"project": name, "clip": clip, "moved_clips": moved}

    @server.tool(
        name="set_timeline_title",
        title="Set timeline title",
        description=(
            "Add a title to timeline project <name>: text on top of all clips, "
            "rendered by render_composite. With <title_id> it changes that "
            "title instead, and omitted settings stay as they are. <style>: "
            "'title' (default; large, in the centre) or 'lower_third' (a name "
            "in a box at the bottom left). <text> is wrapped, and made smaller "
            "if needed, to fit the frame; a line break starts a new line. "
            "<subtitle> is a smaller line below it, such as someone's role; an "
            "empty one removes it. <start_frame> (default 0) and "
            "<duration_frames> (default: four seconds) are timeline frames. A "
            "title over a part without clips is shown on black, and one after "
            "the last clip makes the video longer, for title cards and "
            "credits. Titles do not move along when clips move. The other "
            "settings replace those of the style: <position> (top-left, top, "
            "top-right, left, center, right, bottom-left, bottom, "
            "bottom-right), <size> (0.02-0.5 of the shorter frame side), "
            "<color> and <background> (#RRGGBB, #RRGGBBAA or a name; "
            "background 'none' gives a soft shadow instead of a box), <font> "
            "(a name or file), and <animation> ('fade', 'slide', 'none')."
        ),
    )
    def set_timeline_title(
        name: str,
        text: str | None = None,
        title_id: str | None = None,
        subtitle: str | None = None,
        start_frame: int | None = None,
        duration_frames: int | None = None,
        style: str | None = None,
        position: str | None = None,
        size: float | None = None,
        color: str | None = None,
        background: str | None = None,
        font: str | None = None,
        animation: str | None = None,
    ) -> dict[str, Any]:
        if color is not None:
            _check_color(color, "color")
        if background not in (None, "none"):
            _check_color(background, "background")
        if font is not None:
            _resolve_font(font, "font")
        try:
            title = timeline.set_title(
                name,
                title_id,
                {
                    "text": text, "subtitle": subtitle,
                    "start_frame": start_frame, "duration_frames": duration_frames,
                    "style": style, "position": position, "size": size,
                    "color": color, "background": background, "font": font,
                    "animation": animation,
                },
            )
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {"project": name, "title": title}

    @server.tool(
        name="remove_timeline_title",
        title="Remove timeline title",
        description=(
            "Remove title <title_id> from timeline project <name>. The id is "
            "never reused."
        ),
    )
    def remove_timeline_title(name: str, title_id: str) -> dict[str, Any]:
        try:
            title = timeline.remove_title(name, title_id)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc
        return {"project": name, "title_id": title_id, "removed": True, "title": title}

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
            "entry in the project. Clips are concatenated: start_frame, gaps "
            "and parallel tracks are planning metadata and do not affect the "
            "render yet. The document is validated first (D-022): "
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
            "at build time, so a clip whose file disappeared or no longer "
            "covers its source trim fails with a clear message. The output file is never overwritten; "
            "<output_name> defaults to '<project>_timeline.mp4'. "
            "<geometry> selects the re-encode canvas (stream-copy joins "
            "ignore it): 'first' (default) normalizes to the first clip's "
            "geometry, scaling up or down; 'max' uses the largest "
            "width/height across clips, scaling up or down; 'fit' uses "
            "the largest width/height but never upscales — smaller clips "
            "stay at native size, centered on a black canvas."
        ),
    )
    def build_timeline(
        name: str,
        clip_ids: list[str],
        output_name: str | None = None,
        geometry: str = "first",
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

        images = [clip["id"] for clip in clips if "duration_frames" in clip]
        if images:
            raise ToolError(
                f"build_timeline cannot join still images ({', '.join(images)}); "
                "use render_composite"
            )
        if any(clip.get("layout") for clip in clips):
            warnings.append(
                "build_timeline shows every clip in the full frame; use "
                "render_composite to render layouts"
            )
        if data.get("titles"):
            warnings.append(
                "build_timeline does not draw titles; use render_composite"
            )
        if any(clip.get("transition") for clip in clips):
            warnings.append(
                "build_timeline does not render transitions; use render_composite"
            )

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
            # The stored trim must still fit the freshly probed media (the file
            # on disk is the truth, D-021), using the same rules as add and
            # update (D-027). Seconds become floats only here, for FFmpeg.
            try:
                source = timeline.clip_source_range(clip, summary)
            except timeline.TimelineError as exc:
                raise ToolError(f"{exc} (re-probed {_rel(path)})") from exc
            duration = summary["format"].get("duration_seconds")
            if source.trimmed:
                start = float(source.start)
                end = None if source.end is None else float(source.end)
                trims.append((start, end))
                requested_durations.append(
                    round((duration if end is None else end) - start, 6)
                )
            else:
                trims.append(None)
                requested_durations.append(duration)
            paths.append(path)
            summaries.append(summary)

        out_path = _resolve_output(output_name, default=f"{name}_timeline.mp4")
        method = run_concat(paths, summaries, out_path, trims, geometry=geometry)

        # _render_result registers the render lineage (advisory, D-019) and
        # best-effort probes the output duration; "input" is the first clip.
        result = _render_result(paths[0], out_path, sources=paths, tool="build_timeline")
        result["project"] = name
        result["method"] = method
        result["geometry"] = geometry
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
