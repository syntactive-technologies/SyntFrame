"""MCP server application and entrypoints (DECISIONS.md D-002, D-007).

Production transport is stdio: the MCP host spawns ``run_server.py`` and talks
JSON-RPC over stdin/stdout. The streamable-HTTP mode exists for agent-side
testing where spawning a stdio subprocess is restricted; it binds loopback only.
"""

from __future__ import annotations

import logging
import sys
import time

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import __version__, config, project
from .media import ffmpeg as ffmpeg_runner
from .tools import (
    analysis,
    annotate_video,
    captions,
    composite,
    compose_media,
    cut_points,
    editing,
    effects,
    green_screen,
    inspection,
    lut,
    noise,
    outputs,
    overlay_video,
    pauses,
    montage,
    reframe,
    registry,
    speech,
    spotlight_video,
    stabilize,
    timeline,
    wipe_video,
)

log = logging.getLogger("video_editor")

_STARTED_MONOTONIC = time.monotonic()
_selfcheck_report: dict | None = None

SERVER_NAME = "video-editor"
SERVER_VERSION = __version__
SERVER_DESCRIPTION = (
    "Inspect, trim, concatenate, apply effects, add captions, and compose "
    "music, sound effects, and image overlays onto video over MCP using "
    "FFmpeg."
)
SERVER_INSTRUCTIONS = (
    "Video editing over MCP. Inspect footage with list_input_files and "
    "get_media_info, edit with trim_video and concatenate_videos, verify "
    "results with list_output_files and get_output_info, and manage finished "
    "renders with delete_output and rename_output. Apply effects with "
    "extract_thumbnail, preview_frames, apply_color, set_volume, fade, "
    "scale_video, crop_video, and apply_blur, apply_sharpen, or stack "
    "several effects in one render with combine_effects. Apply the colour "
    "look of a .cube file with apply_lut. Burn subtitles "
    "with add_captions (from an .srt file or written out, per-caption font, "
    "size, color, outline, box, alignment, offsets, margins, shadow, "
    "bold/italic, presets, fade/slide in-out, and word-wrap). "
    "Layer resources onto footage with compose_media (background music mixed "
    "or replacing the audio, optionally ducked under speech with duck_db, "
    "sound effects on top, and full-screen or "
    "picture-in-picture image overlays in one render). "
    "Overlay a second video on top of footage with overlay_video (picture-in-picture "
    "corner or center placement, pixel width or proportional scale, entry time and "
    "duration, and background/mix/overlay/none audio handling). "
    "Join two videos with a transition with wipe_video (wipe, slide, or smooth "
    "with left_to_right/right_to_left/top_to_bottom/bottom_to_top direction, "
    "or direction-independent fade, dissolve, fadeblack, fadewhite, fadegrays; "
    "configurable duration, mix/outgoing/incoming/none audio handling). "
    "Draw attention to a detail with spotlight_video (one call freezes a "
    "frame, dims all but a circle or rectangle, zooms to it and back, and "
    "resumes playback), or with annotate_video (one call freezes a frame, "
    "mutes its colours, draws a circle or arrow with an optional label, and "
    "resumes playback). "
    "Replace a green or blue screen with replace_background. "
    "Clean up hiss and hum with reduce_noise, and shaky footage with "
    "stabilize_video. "
    "Make a vertical or square version with reframe_video. "
    "Turn speech into an .srt subtitle file with create_subtitles; with "
    "word_times, add_captions can highlight each word as it is said. "
    "Cut out the pauses in speech in one call with remove_pauses. "
    "Cut clips to the beat of a song in one call with create_montage. "
    "Find where to cut with find_cut_points (shot changes and pauses in the "
    "sound). "
    "Analyze audio with analyze_audio (duration, estimated tempo/BPM, onsets, "
    "and loudness profile of any input's audio track) to plan cuts to the beat. "
    "Track provenance with the asset registry: register_asset links a file to "
    "the assets it was derived from, get_asset_history walks the lineage chain, "
    "and list_assets/get_asset_info report status (rename_output and "
    "delete_output keep it in sync). "
    "Build multi-clip sequences with timeline projects: "
    "create_timeline_project (starts with a video track and an audio track), "
    "add_timeline_clip (footage, resources, or earlier renders; choose the "
    "track, start frame, source trim, and volume), update_timeline_clip and "
    "remove_timeline_clip to edit placements, set_timeline_clip_layout to put "
    "a clip or logo in part of the frame, set_timeline_transition to "
    "blend a clip into the next (rendered by render_composite), "
    "set_timeline_title for title cards, name labels and credits (also "
    "rendered by render_composite), "
    "add_timeline_track for more "
    "layers, build_timeline (validates the project, then joins clips in "
    "order with the same strategy as concatenate_videos), "
    "render_composite (composites the project as layers on a black canvas "
    "with mixed audio: overlaps across video tracks allowed, gaps render "
    "black; preview=true is a fast, small version to check the edit first), "
    "list_timeline_projects, get_timeline_project, and "
    "delete_timeline_project (project plans live under projects/; their "
    "renders go to output/). "
    "Inputs under input/ are read-only; every render is written to output/ "
    "and existing outputs are never overwritten."
)


def create_server() -> MCPServer:
    """Build the MCPServer and register all tool modules (M3 inspection, M4
    editing/outputs/effects, captions, media composition, audio analysis,
    asset registry, M5.2 timeline projects) and the /health HTTP endpoint."""
    server = MCPServer(
        name=SERVER_NAME,
        version=SERVER_VERSION,
        description=SERVER_DESCRIPTION,
        instructions=SERVER_INSTRUCTIONS,
    )
    inspection.register(server)
    editing.register(server)
    effects.register(server)
    lut.register(server)
    outputs.register(server)
    captions.register(server)
    compose_media.register(server)
    overlay_video.register(server)
    wipe_video.register(server)
    spotlight_video.register(server)
    annotate_video.register(server)
    green_screen.register(server)
    analysis.register(server)
    cut_points.register(server)
    noise.register(server)
    pauses.register(server)
    reframe.register(server)
    montage.register(server)
    speech.register(server)
    stabilize.register(server)
    registry.register(server)
    timeline.register(server)
    composite.register(server)
    _register_http_routes(server)
    return server


def _register_http_routes(server: MCPServer) -> None:
    """Attach plain-HTTP endpoints that sit next to the MCP transport.

    The MCP SDK serves these custom routes on both HTTP transports
    (streamable-http and sse) without authorization; they are inert under
    stdio, where no HTTP server exists.
    """

    @server.custom_route("/health", methods=["GET"], name="health")
    async def health(request: Request) -> Response:
        """Liveness probe returning a small JSON payload for browser/curl."""
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVER_NAME,
                "version": SERVER_VERSION,
                "uptime_seconds": round(time.monotonic() - _STARTED_MONOTONIC, 3),
                "selfcheck": _selfcheck_report,
            }
        )


def startup_selfcheck() -> dict:
    """Create project dirs and probe FFmpeg reachability; return a report."""
    global _selfcheck_report
    report: dict = {
        "project_root": str(project.PROJECT_ROOT),
        "ffmpeg": "unavailable",
        "ffprobe": "unavailable",
    }
    project.ensure_project_dirs()
    log.info("project folder: %s", project.PROJECT_ROOT)
    try:
        toolchain = config.get_toolchain()
        report["ffmpeg"] = ffmpeg_runner.tool_version(toolchain.ffmpeg)
        report["ffprobe"] = ffmpeg_runner.tool_version(toolchain.ffprobe)
        log.info("toolchain OK: %s | %s", report["ffmpeg"], report["ffprobe"])
    except config.ToolchainError as exc:
        report["ffmpeg"] = f"unavailable: {exc}"
        log.warning("toolchain unavailable: %s", exc)
    _selfcheck_report = report
    return report


def main() -> None:
    """stdio entrypoint used by MCP hosts (production)."""
    # Under stdio, stdout carries JSON-RPC only: logs must go to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    startup_selfcheck()
    create_server().run(transport="stdio")


def serve_http(host: str = "127.0.0.1", port: int = 8765, path: str = "/mcp") -> None:
    """Streamable-HTTP entrypoint for agent-side testing (D-007)."""
    logging.basicConfig(level=logging.INFO)
    startup_selfcheck()
    create_server().run(
        transport="streamable-http",
        host=host,
        port=port,
        streamable_http_path=path,
    )
