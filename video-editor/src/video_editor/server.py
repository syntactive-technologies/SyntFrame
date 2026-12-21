"""MCP server application and entrypoints (DECISIONS.md D-002, D-007).

Production transport is stdio: the MCP host spawns ``run_server.py`` and talks
JSON-RPC over stdin/stdout. The streamable-HTTP mode exists for agent-side
testing where spawning a stdio subprocess is restricted; it binds loopback only.
"""

from __future__ import annotations

import logging
import sys

from mcp.server.mcpserver import MCPServer

from . import config, project
from .media import ffmpeg as ffmpeg_runner
from .tools import (
    analysis,
    captions,
    compose_media,
    editing,
    effects,
    inspection,
    outputs,
    registry,
    timeline,
)

log = logging.getLogger("video_editor")

SERVER_NAME = "video-editor"
SERVER_VERSION = "0.1.0"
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
    "several effects in one render with combine_effects. Burn subtitles "
    "with add_captions (per-caption font, "
    "size, color, outline, box, and alignment). "
    "Layer resources onto footage with compose_media (background music mixed "
    "or replacing the audio, sound effects on top, and full-screen or "
    "picture-in-picture image overlays in one render). "
    "Analyze audio with analyze_audio (duration, estimated tempo/BPM, onsets, "
    "and loudness profile of any input's audio track) to plan cuts to the beat. "
    "Track provenance with the asset registry: register_asset links a file to "
    "the assets it was derived from, get_asset_history walks the lineage chain, "
    "and list_assets/get_asset_info report status (rename_output and "
    "delete_output keep it in sync). "
    "Build multi-clip sequences with timeline projects: "
    "create_timeline_project, add_timeline_clip (footage, resources, or "
    "earlier renders), build_timeline (joins clips in order with the same "
    "strategy as concatenate_videos), list_timeline_projects, "
    "get_timeline_project, and delete_timeline_project (project plans live "
    "under projects/; their renders go to output/). "
    "Inputs under input/ are read-only; every render is written to output/ "
    "and existing outputs are never overwritten."
)


def create_server() -> MCPServer:
    """Build the MCPServer and register all tool modules (M3 inspection, M4
    editing/outputs/effects, captions, media composition, audio analysis,
    asset registry, M5.1 timeline projects)."""
    server = MCPServer(
        name=SERVER_NAME,
        version=SERVER_VERSION,
        description=SERVER_DESCRIPTION,
        instructions=SERVER_INSTRUCTIONS,
    )
    inspection.register(server)
    editing.register(server)
    effects.register(server)
    outputs.register(server)
    captions.register(server)
    compose_media.register(server)
    analysis.register(server)
    registry.register(server)
    timeline.register(server)
    return server


def startup_selfcheck() -> dict:
    """Create project dirs and probe FFmpeg reachability; return a report."""
    report: dict = {
        "project_root": str(project.PROJECT_ROOT),
        "ffmpeg": "unavailable",
        "ffprobe": "unavailable",
    }
    project.ensure_project_dirs()
    try:
        toolchain = config.get_toolchain()
        report["ffmpeg"] = ffmpeg_runner.tool_version(toolchain.ffmpeg)
        report["ffprobe"] = ffmpeg_runner.tool_version(toolchain.ffprobe)
        log.info("toolchain OK: %s | %s", report["ffmpeg"], report["ffprobe"])
    except config.ToolchainError as exc:
        report["ffmpeg"] = f"unavailable: {exc}"
        log.warning("toolchain unavailable: %s", exc)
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
