"""Asset registry tools (D-018): register_asset, list_assets, get_asset_info,
get_asset_history.

The registry is a JSON document at ``.registry/assets.json`` (atomic writes,
process lock, corrupt-file tolerance — see :mod:`video_editor.asset_registry`).
Path arguments are project-relative POSIX strings resolved through
:func:`project.resolve_chain_input`, which accepts footage, resources, and
previous renders under ``output/`` with the same containment rules as input
resolution (traversal and junction escapes rejected). The registry is advisory:
no media tool depends on it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import asset_registry, project

_KINDS = ("input", "output")
_LIVE_STATUSES = ("ok", "missing", "renamed", "deleted")


def register(server: MCPServer) -> None:
    """Register the asset registry tools on *server* (called from create_server)."""

    def _resolve(raw: str, *, must_exist: bool) -> tuple[Path, str]:
        try:
            resolved = project.resolve_chain_input(raw, must_exist=must_exist)
        except project.PathSafetyError as exc:
            raise ToolError(str(exc)) from exc
        return resolved, asset_registry.rel_path(resolved)

    @server.tool(
        name="register_asset",
        title="Register asset",
        description=(
            "Record a footage, resource, or output file in the persistent "
            "asset registry (.registry/assets.json), optionally linking it to "
            "the assets it was derived from (lineage sources). Paths are "
            "project-relative (e.g. input/footage/clip.mp4 or "
            "output/render.mp4) and must exist; sources must also exist and "
            "resolve inside input/footage/, input/resources/<category>/, or "
            "output/. An asset cannot list itself as a source. Re-registering "
            "a path bumps its version. Returns the entry: {path, kind, "
            "version, status, sources, tool, notes, renamed_from, "
            "registered_at, updated_at}."
        ),
    )
    def register_asset(
        path: str, sources: list[str] | None = None, notes: str = ""
    ) -> dict[str, Any]:
        resolved, rel = _resolve(path, must_exist=True)
        source_paths: list[Path] = []
        seen: set[str] = set()
        for raw in sources or []:
            source, source_rel = _resolve(raw, must_exist=True)
            if source_rel == rel:
                raise ToolError("an asset cannot list itself as a source")
            if source_rel not in seen:
                seen.add(source_rel)
                source_paths.append(source)
        try:
            return asset_registry.register(resolved, sources=source_paths, notes=notes)
        except asset_registry.RegistryError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(
        name="list_assets",
        title="List registered assets",
        description=(
            "List registry entries with path, kind (input/output), version, "
            "live status (ok/missing/renamed/deleted), sources, and "
            "timestamps. Optional filters: kind ('input' or 'output') and "
            "status. Sorted by path. Returns {count, assets: [...]}."
        ),
    )
    def list_assets(kind: str | None = None, status: str | None = None) -> dict[str, Any]:
        if kind is not None and kind not in _KINDS:
            raise ToolError(f"kind must be one of {', '.join(_KINDS)}")
        if status is not None and status not in _LIVE_STATUSES:
            raise ToolError(f"status must be one of {', '.join(_LIVE_STATUSES)}")
        assets = asset_registry.list_assets(kind=kind, status=status)
        return {"count": len(assets), "assets": assets}

    @server.tool(
        name="get_asset_info",
        title="Get asset info",
        description=(
            "Return the registry entry for one asset path (footage, resource, "
            "or output file), including its live status (an 'ok' entry whose "
            "file was removed externally reports 'missing'). ToolError when "
            "the path is not registered or does not resolve inside the "
            "project asset roots."
        ),
    )
    def get_asset_info(path: str) -> dict[str, Any]:
        _, rel = _resolve(path, must_exist=False)
        entry = asset_registry.get(rel)
        if entry is None:
            raise ToolError(
                f"no asset registered for {rel!r}; use register_asset first"
            )
        return entry

    @server.tool(
        name="get_asset_history",
        title="Get asset history",
        description=(
            "Walk the lineage chain of a registered asset: the entry itself "
            "followed by its registered sources, transitively (cycle-safe, "
            "breadth-first). Sources that are not registered appear as stubs "
            "with registered=false. ToolError when the path is not registered. "
            "Returns {path, chain: [{path, registered, status, ...}, ...]}."
        ),
    )
    def get_asset_history(path: str) -> dict[str, Any]:
        _, rel = _resolve(path, must_exist=False)
        try:
            chain = asset_registry.history(rel)
        except asset_registry.RegistryError as exc:
            raise ToolError(str(exc)) from exc
        return {"path": rel, "chain": chain}