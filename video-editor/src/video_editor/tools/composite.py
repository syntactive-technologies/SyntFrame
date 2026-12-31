"""The ``render_composite`` MCP tool (M6.1).

The render integration for the M6 compositor: load a timeline project,
plan it with :func:`compositor.plan_composite`, and render the plan in a
single FFmpeg invocation whose ``filter_complex`` joins the video graph
(:func:`composite_graph.build_video_filter_graph`, layers over a black
canvas) and the audio graph
(:func:`composite_audio_graph.build_audio_filter_graph`, inputs mixed over
a silence base). Unlike ``build_timeline`` (a sequential D-022 join),
clips on different video tracks may overlap in time and gaps render as
black canvas; the result is always re-encoded (libx264 CRF 18 + AAC
192k) and always carries an audio stream — plans without audio inputs
render silence for the full duration.

Unlike the graph builders, this module touches the project tree and
FFmpeg: it re-probes every selected clip at render time (the stored
snapshot is a hint, D-021), resolves ``-i`` entries in the same order
the summaries are handed to the planner so ``input_index`` matches, and
records the render in the project's build history (advisory, D-019).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import project, timeline
from . import compositor, composite_audio_graph, composite_graph
from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_summary,
    _render_result,
    _resolve_output,
    _run_ffmpeg_or_raise,
)
from .timeline import _resolve_clip_path


def register(server: MCPServer) -> None:
    @server.tool(
        name="render_composite",
        title="Render composite",
        description=(
            "Render a timeline project as a layered composite (M6): every "
            "selected clip is composited onto a black canvas at its "
            "timeline position (gaps render black; clips on different "
            "video tracks may overlap in time, top tracks drawn over "
            "lower ones; set_timeline_clip_layout places a clip in part of "
            "the frame; clips joined with set_timeline_transition blend into "
            "each other), and all audio inputs are mixed over a silence "
            "base. The output is re-encoded (libx264 CRF 18 + AAC 192k) "
            "at the project's fps and always carries an audio stream "
            "(pure silence when no audio inputs are present). Pass "
            "<clip_ids> to render a subset (default: every clip in the "
            "project, in document order). Every clip is re-probed before "
            "rendering; placement errors from validation refuse the "
            "render. Renders go to output/ as bare filenames and are "
            "never overwritten; the default name is '<project>_composite.mp4'."
        ),
    )
    def render_composite(
        name: str,
        clip_ids: list[str] | None = None,
        output_name: str | None = None,
    ) -> dict[str, Any]:
        try:
            data = timeline.load_project(name)
        except timeline.TimelineError as exc:
            raise ToolError(str(exc)) from exc

        # Resolve the selection to a concrete ordered id list first: the
        # -i order and the summaries list handed to plan_composite must
        # agree, because input_index is the position in that list.
        if clip_ids is None:
            ordered_ids = [clip["id"] for clip in data["clips"]]
        else:
            if not clip_ids:
                raise ToolError(
                    "clip_ids must not be empty; omit it to render all clips "
                    "or list at least one clip"
                )
            if len(set(clip_ids)) != len(clip_ids):
                raise ToolError("clip_ids must not contain duplicates")
            ordered_ids = list(clip_ids)
        if not ordered_ids:
            raise ToolError(
                f"timeline project {name!r} has no clips to render; "
                "add clips with add_timeline_clip first"
            )

        # Validation gate, as in build_timeline: placement errors refuse
        # before any probing or rendering; warnings are advisory.
        errors, warnings = timeline.validate_document(data)
        if errors:
            raise ToolError(
                f"timeline project {name!r} is invalid: " + "; ".join(errors)
            )

        paths: list[Path] = []
        summaries: list[dict[str, Any]] = []
        for clip_id in ordered_ids:
            clip = timeline.find_clip(data, clip_id)
            if clip is None:
                raise ToolError(
                    f"clip {clip_id!r} is not in timeline project {name!r}"
                )
            path = _resolve_clip_path(clip)
            paths.append(path)
            summaries.append(_probe_summary(path))

        # plan_composite validates stream requirements, volumes, and the
        # summary alignment; a list aligned with ordered_ids makes
        # input_index == position in paths, i.e. the -i order below.
        plan = compositor.plan_composite(data, ordered_ids, summaries)

        out_path = _resolve_output(output_name, default=f"{name}_composite.mp4")

        argv: list[str] = ["-hide_banner", "-loglevel", "error", "-n"]
        for path in paths:
            argv += ["-i", str(path)]
        filter_complex = ";".join(
            [
                composite_graph.build_video_filter_graph(plan),
                composite_audio_graph.build_audio_filter_graph(plan),
            ]
        )
        argv += [
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            "[aout]",
        ]
        argv += _VIDEO_ARGS + _AUDIO_ARGS + _FASTSTART + [str(out_path)]
        _run_ffmpeg_or_raise(argv)

        result = _render_result(
            paths[0], out_path, sources=paths, tool="render_composite"
        )
        result["project"] = name
        result["method"] = "composite"
        result["clip_ids"] = ordered_ids
        result["plan"] = {
            "fps": plan.fps,
            "output_width": plan.output_width,
            "output_height": plan.output_height,
            "sample_rate_hz": plan.sample_rate_hz,
            "total_frames": plan.total_frames,
            "duration_seconds": plan.duration_seconds,
            "video_layers": [
                {
                    "clip_id": layer.clip_id,
                    "track_id": layer.track_id,
                    "source_path": layer.source_path,
                    "timeline_start_frame": layer.timeline_start_frame,
                    "timeline_end_frame": layer.timeline_end_frame,
                    "transition_frames": layer.transition_frames,
                    "layout": layer.layout,
                }
                for layer in plan.video_layers
            ],
            "audio_input_count": len(plan.audio_inputs),
        }
        if warnings:
            result["validation_warnings"] = warnings

        # The render already succeeded; a project-record problem must not
        # fail the tool (advisory principle, D-019) — report it as a warning.
        try:
            build = timeline.record_build(
                name,
                ordered_ids,
                out_path,
                "composite",
                duration_seconds=result.get("output_duration_seconds"),
                size_bytes=result["output_size_bytes"],
            )
            result["build_id"] = build["id"]
        except timeline.TimelineError as exc:
            result["build_warning"] = str(exc)
        return result
