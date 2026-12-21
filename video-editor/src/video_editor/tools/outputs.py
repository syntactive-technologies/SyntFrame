"""Output tools (M4): list_output_files, get_output_info, delete_output,
rename_output.

Both tools operate exclusively inside ``output/`` (D-003/D-005): names are
bare filenames resolved by ``project.resolve_output_name``, so traversal and
absolute paths are rejected. ``list_output_files`` shares its inventory shape
with ``get_project_status`` via :mod:`.common`. ``rename_output`` and
``delete_output`` keep the asset registry (D-018) in sync on a best-effort
basis: registry problems are logged but never fail the file operation.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import asset_registry, project
from ..media import ffmpeg as runner
from ..media import probe as probe_mod
from .common import output_inventory

log = logging.getLogger("video_editor")


def register(server: MCPServer) -> None:
    """Register the output tools on *server* (called from create_server)."""

    @server.tool(
        name="list_output_files",
        title="List output files",
        description=(
            "List every file under output/ (recursively) with its project-"
            "relative path, size in bytes, and last-modified time (UTC). "
            "Sorted by path. Returns {count, files: [{path, size_bytes, "
            "modified_at}, ...]}."
        ),
    )
    def list_output_files() -> dict[str, Any]:
        files = output_inventory()
        return {"count": len(files), "files": files}

    @server.tool(
        name="get_output_info",
        title="Get output file info",
        description=(
            "Probe a single file inside output/ and report its container "
            "format, duration, size, bit rate, and per-stream video/audio "
            "summaries. The name must be a bare filename that exists in "
            "output/; otherwise a ToolError is returned."
        ),
    )
    def get_output_info(name: str) -> dict[str, Any]:
        try:
            resolved = project.resolve_output_name(name)
        except project.PathSafetyError as exc:
            raise ToolError(str(exc)) from exc
        if not resolved.is_file():
            raise ToolError(
                f"{name!r} is not an existing file in output/"
            )
        try:
            summary = probe_mod.probe_media(resolved)
        except runner.FFmpegError as exc:
            raise ToolError(runner.error_message(exc)) from exc
        except probe_mod.ProbeFormatError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "name": resolved.name,
            "path": resolved.relative_to(project.PROJECT_ROOT).as_posix(),
            "size_bytes": resolved.stat().st_size,
            **summary,
        }

    @server.tool(
        name="delete_output",
        title="Delete output file",
        description=(
            "Permanently delete a single file inside output/. The name must "
            "be a bare filename that exists in output/; the deletion cannot "
            "be undone. Use list_output_files to find candidates. Returns "
            "{name, path, deleted_bytes}."
        ),
    )
    def delete_output(name: str) -> dict[str, Any]:
        try:
            resolved = project.resolve_output_name(name)
        except project.PathSafetyError as exc:
            raise ToolError(str(exc)) from exc
        if not resolved.is_file():
            raise ToolError(
                f"{name!r} is not an existing file in output/"
            )
        size = resolved.stat().st_size
        try:
            resolved.unlink()
        except OSError as exc:
            raise ToolError(f"cannot delete {name!r}: {exc}") from exc
        _sync_registry_deleted(resolved)
        return {
            "name": resolved.name,
            "path": resolved.relative_to(project.PROJECT_ROOT).as_posix(),
            "deleted_bytes": size,
        }

    @server.tool(
        name="rename_output",
        title="Rename output file",
        description=(
            "Rename a file inside output/ (same directory, new bare "
            "filename). The source must exist and the target must not exist "
            "already (outputs are never overwritten). Returns "
            "{old_name, new_name, path, size_bytes}."
        ),
    )
    def rename_output(name: str, new_name: str) -> dict[str, Any]:
        try:
            resolved = project.resolve_output_name(name)
        except project.PathSafetyError as exc:
            raise ToolError(str(exc)) from exc
        if not resolved.is_file():
            raise ToolError(
                f"{name!r} is not an existing file in output/"
            )
        try:
            target = project.resolve_output_name(new_name)
        except project.PathSafetyError as exc:
            raise ToolError(str(exc)) from exc
        if target == resolved:
            raise ToolError("new_name is the same as the current name")
        if target.exists():
            raise ToolError(
                "target output file already exists (not overwriting): "
                f"{target.relative_to(project.PROJECT_ROOT).as_posix()}"
            )
        size = resolved.stat().st_size
        try:
            resolved.rename(target)
        except OSError as exc:
            raise ToolError(f"cannot rename {name!r}: {exc}") from exc
        _sync_registry_renamed(resolved, target)
        return {
            "old_name": resolved.name,
            "new_name": target.name,
            "path": target.relative_to(project.PROJECT_ROOT).as_posix(),
            "size_bytes": size,
        }


def _sync_registry_deleted(resolved: Path) -> None:
    """Best-effort registry update after a successful delete (D-018)."""
    try:
        asset_registry.mark_deleted(project.rel_of(resolved))
    except Exception as exc:  # registry issues must never fail the deletion
        log.warning("registry update failed after delete_output: %s", exc)


def _sync_registry_renamed(old: Path, new: Path) -> None:
    """Best-effort registry update after a successful rename (D-018)."""
    try:
        asset_registry.mark_renamed(project.rel_of(old), project.rel_of(new))
    except Exception as exc:  # registry issues must never fail the rename
        log.warning("registry update failed after rename_output: %s", exc)
