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

import dataclasses
import shutil
from fractions import Fraction
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import project, timeline
from . import compositor, composite_audio_graph, composite_graph, title_graph
from .captions import _make_tmp_dir
from .common import (
    _AUDIO_ARGS,
    _FASTSTART,
    _VIDEO_ARGS,
    _probe_summary,
    _render_result,
    _resolve_output,
    _run_ffmpeg_or_raise,
)
from .reframe import _even, _is_hd
from .timeline import _resolve_clip_path

_PREVIEW_SIDE = 360  # shorter side of a preview, in pixels
_PREVIEW_ARGS = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23"]


def _preview_path(name: str) -> Path:
    """A free name, so that the next preview needs no name either."""
    number = 1
    while True:
        file_name = f"{name}_preview{number}.mp4"
        if not (project.OUTPUT_DIR / file_name).exists():
            return _resolve_output(file_name, default=file_name)
        number += 1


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
            "each other), titles from set_timeline_title are drawn on top, "
            "and all audio inputs are mixed over a silence "
            "base. The output is re-encoded (libx264 CRF 18 + AAC 192k) "
            "at the project's fps and always carries an audio stream "
            "(pure silence when no audio inputs are present). Pass "
            "<clip_ids> to render a subset (default: every clip in the "
            "project, in document order); titles after the last of those clips "
            "are then left out. Every clip is re-probed before "
            "rendering; placement errors from validation refuse the "
            "render. Renders go to output/ as bare filenames and are "
            "never overwritten; the default name is '<project>_composite.mp4'. "
            "preview=true makes a small, rough version several times faster, to "
            "check the edit before the full render: same length, fps, layers, "
            "titles and sound, with the shorter side at most 360 pixels. It is "
            "named '<project>_preview1.mp4', 2, 3 and so on, and is not listed "
            "as a build of the project."
        ),
    )
    def render_composite(
        name: str,
        clip_ids: list[str] | None = None,
        output_name: str | None = None,
        preview: bool = False,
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

        # Titles can go on after the last clip, for closing credits. Not when
        # only some clips are rendered: the titles of the others would follow.
        titles = data.get("titles") or []
        end = max((t["start_frame"] + t["duration_frames"] for t in titles), default=0)
        if clip_ids is None and end > plan.total_frames:
            plan = dataclasses.replace(
                plan, total_frames=end, duration_seconds=end / plan.fps
            )
        titles = [t for t in titles if t["start_frame"] < plan.total_frames]

        if preview and output_name is None:
            out_path = _preview_path(name)
        else:
            out_path = _resolve_output(output_name, default=f"{name}_composite.mp4")

        size = plan.output_width, plan.output_height
        # The colours of a preview follow the size of the full render.
        hd = _is_hd(*size)
        scale = min(_PREVIEW_SIDE / min(size), 1.0) if preview else 1.0
        if scale < 1:
            plan = dataclasses.replace(
                plan,
                output_width=_even(Fraction(size[0] * _PREVIEW_SIDE, min(size))),
                output_height=_even(Fraction(size[1] * _PREVIEW_SIDE, min(size))),
            )

        argv: list[str] = ["-hide_banner", "-loglevel", "error", "-n"]
        for path in paths:
            argv += ["-i", str(path)]
        tmp_dir = _make_tmp_dir() if titles else None
        try:
            # Drawn at full size, so that a preview breaks the lines the same way.
            images = [
                title_graph.draw(title, index, *size, tmp_dir).shrink(scale)
                for index, title in enumerate(titles)
            ]
            for image in images:
                argv += ["-i", str(image.path)]
            graph = [
                composite_graph.build_video_filter_graph(
                    plan, output="untitled" if images else "picture", hd=hd
                ),
                *title_graph.title_filters(
                    images, first_input=len(paths), fps=plan.fps,
                    width=plan.output_width, height=plan.output_height,
                    source="untitled", output="picture", hd=hd,
                ),
                # Players would take a small picture for BT.601.
                "[picture]" + (
                    "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709"
                    if hd and scale < 1 else "null"
                ) + "[vout]",
                composite_audio_graph.build_audio_filter_graph(plan),
            ]
            argv += [
                "-filter_complex",
                ";".join(graph),
                "-map",
                "[vout]",
                "-map",
                "[aout]",
            ]
            argv += _PREVIEW_ARGS if preview else _VIDEO_ARGS
            argv += _AUDIO_ARGS + _FASTSTART + [str(out_path)]
            _run_ffmpeg_or_raise(argv)
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)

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
            "titles": [
                {
                    "title_id": title["id"],
                    "text": title["text"],
                    "timeline_start_frame": title["start_frame"],
                    "timeline_end_frame": min(
                        title["start_frame"] + title["duration_frames"],
                        plan.total_frames,
                    ),
                }
                for title in titles
            ],
            "audio_input_count": len(plan.audio_inputs),
        }
        if warnings:
            result["validation_warnings"] = warnings

        if preview:
            result["preview"] = True
            return result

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
