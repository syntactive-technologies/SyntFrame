"""Inspection tools (M3): list_input_files, get_media_info, get_project_status.

All three tools are read-only. Anticipated failures — path-safety violations,
missing files, FFmpeg/ffprobe problems — are raised as ``ToolError`` so
clients receive ``is_error=True`` results carrying actionable messages
(DECISIONS.md D-004). Anything else falls through to the SDK's crash
handling (generic client message, server-side traceback).

M4: probe parsing moved to :mod:`video_editor.media.probe` (shared with the
output tools) and the output/ inventory moved to :mod:`.common`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import config, project
from ..media import ffmpeg as runner
from ..media import probe as probe_mod
from .common import output_inventory

# Categories accepted by list_input_files: footage plus the resource categories.
VALID_CATEGORIES: tuple[str, ...] = ("footage", *project.RESOURCE_CATEGORIES)

def register(server: MCPServer) -> None:
    """Register the inspection tools on *server* (called from create_server)."""

    server_name = server.name
    server_version = server.version

    @server.tool(
        name="list_input_files",
        title="List input files",
        description=(
            "List media files under input/ (footage and resources), recursively. "
            "Each entry reports its project-relative POSIX path, size in bytes, "
            "and lowercased extension. Pass 'category' to restrict the listing "
            "to 'footage' or one resource category ('images', 'audio', 'fonts', "
            "'other'); omit it to list everything."
        ),
    )
    def list_input_files(category: str | None = None) -> dict[str, Any]:
        if category is not None:
            category = category.strip().lower()
            if category not in VALID_CATEGORIES:
                raise ToolError(
                    f"unknown category {category!r}; expected 'footage' or one "
                    f"of {', '.join(project.RESOURCE_CATEGORIES)}"
                )
        files: list[dict[str, Any]] = []
        for root in _category_roots(category):
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    size = path.stat().st_size
                except OSError:
                    continue  # vanished mid-scan
                files.append(
                    {
                        "path": path.relative_to(project.PROJECT_ROOT).as_posix(),
                        "size_bytes": size,
                        "extension": path.suffix.lower(),
                    }
                )
        files.sort(key=lambda item: item["path"])
        return {"category": category or "all", "count": len(files), "files": files}

    @server.tool(
        name="get_media_info",
        title="Get media info",
        description=(
            "Probe one input media file with ffprobe and return a typed summary: "
            "container format, duration, size, video streams (codec, resolution, "
            "fps, pixel format), and audio streams (codec, channels, sample "
            "rate). The path must live under input/footage/, "
            "input/resources/<category>/, or output/ (D-020 chaining)."
        ),
    )
    def get_media_info(path: str) -> dict[str, Any]:
        try:
            resolved = project.resolve_chain_input(path)
        except project.PathSafetyError as exc:
            raise ToolError(str(exc)) from exc
        try:
            summary = probe_mod.probe_media(resolved)
        except runner.FFmpegError as exc:
            raise ToolError(runner.error_message(exc)) from exc
        except probe_mod.ProbeFormatError as exc:
            raise ToolError(
                f"ffprobe returned unparsable JSON for {path!r}: {exc}"
            ) from exc
        return {
            "path": resolved.relative_to(project.PROJECT_ROOT).as_posix(),
            "size_bytes": resolved.stat().st_size,
            **summary,
        }

    @server.tool(
        name="get_project_status",
        title="Project status",
        description=(
            "Report server identity, project root, directory readiness, FFmpeg "
            "toolchain versions, input file counts per category, and the current "
            "output/ inventory (path, size, modified time). Read-only; safe to "
            "call at any time."
        ),
    )
    def get_project_status() -> dict[str, Any]:
        return {
            "server": {"name": server_name, "version": server_version},
            "project_root": str(project.PROJECT_ROOT),
            "directories": {
                directory.relative_to(project.PROJECT_ROOT).as_posix(): directory.is_dir()
                for directory in project.PROJECT_DIRS
            },
            "toolchain": _toolchain_report(),
            "inputs": _input_counts(),
            "outputs": output_inventory(),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }


def _category_roots(category: str | None) -> tuple[Path, ...]:
    if category is None:
        return (
            project.FOOTAGE_DIR,
            *(project.RESOURCES_DIR / c for c in project.RESOURCE_CATEGORIES),
        )
    if category == "footage":
        return (project.FOOTAGE_DIR,)
    return (project.RESOURCES_DIR / category,)


def _toolchain_report() -> dict[str, str]:
    try:
        toolchain = config.get_toolchain()
    except config.ToolchainError as exc:
        return {"status": "unavailable", "detail": str(exc)}
    report: dict[str, str] = {"status": "ok"}
    for label, exe in (("ffmpeg", toolchain.ffmpeg), ("ffprobe", toolchain.ffprobe)):
        try:
            report[label] = runner.tool_version(exe)
        except runner.FFmpegError as exc:
            report[label] = f"error: {exc}"
    return report


def _count_files(root: Path) -> int:
    if not root.is_dir():
        return 0
    return sum(1 for path in root.rglob("*") if path.is_file())


def _input_counts() -> dict[str, int]:
    counts = {"footage": _count_files(project.FOOTAGE_DIR)}
    for category in project.RESOURCE_CATEGORIES:
        counts[category] = _count_files(project.RESOURCES_DIR / category)
    counts["total"] = sum(counts.values())
    return counts
