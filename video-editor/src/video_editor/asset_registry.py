"""Persistent asset registry and lineage (DECISIONS.md D-018).

The registry is a single JSON document at ``.registry/assets.json`` mapping
project-relative POSIX paths to asset entries:

    {"version": 1, "assets": {"output/render.mp4": {...}, ...}}

Each entry records ``kind`` ("input" or "output"), ``sources`` (the assets it
was derived from, as relative paths), ``tool``, ``notes``, an integer
``version`` bumped on every re-registration, a ``status``
("ok"/"renamed"/"deleted"), and registration timestamps. ``get_asset_history``
walks the ``sources`` graph transitively with a cycle guard.

Durability rules:

* every mutation holds a module-level :class:`threading.RLock` and writes are
  atomic (temp file + ``os.replace``);
* an unreadable/corrupt registry file is quarantined as
  ``assets.json.corrupt-<timestamp>`` and the registry starts fresh;
* malformed individual entries are skipped at load time, never fatal.

The registry is advisory: file operations (renders, renames, deletes) never
fail because of registry problems. ``outputs.py`` keeps status in sync after
successful renames/deletes on a best-effort basis.

Auto-registration (D-020): media tools register their results through
:func:`register_render`, which ensures every input is present as an original
(idempotent — an existing entry keeps its version) and records the output
with the producing tool's name, so lineage is captured without any manual
``register_asset`` call.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import project

log = logging.getLogger("video_editor")

REGISTRY_DIR: Path = project.PROJECT_ROOT / ".registry"
REGISTRY_FILE: Path = REGISTRY_DIR / "assets.json"
REGISTRY_FORMAT_VERSION = 1

STATUSES: tuple[str, ...] = ("ok", "renamed", "deleted")
# "missing" is a live status computed at read time, never stored.

_lock = threading.RLock()


class RegistryError(Exception):
    """A registry operation cannot be completed (wrapped into ToolError)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rel_path(path: Path) -> str:
    """Project-relative POSIX key for *path* (must live under the root)."""
    return project.rel_of(path)


def _abs(rel: str) -> Path:
    return project.PROJECT_ROOT / rel


def _kind_of(path: Path) -> str:
    return "output" if path.is_relative_to(project.OUTPUT_DIR.resolve()) else "input"


def _new_entry(
    path: Path,
    *,
    sources: list[str],
    notes: str,
    tool: str | None,
) -> dict[str, Any]:
    """A fresh entry dict for *path* (caller validates *path* and *sources*)."""
    now = _now()
    return {
        "path": rel_path(path),
        "kind": _kind_of(path),
        "sources": sources,
        "tool": tool,
        "notes": notes,
        "version": 1,
        "status": "ok",
        "renamed_from": None,
        "registered_at": now,
        "updated_at": now,
    }


def _empty() -> dict[str, Any]:
    return {"version": REGISTRY_FORMAT_VERSION, "assets": {}}


def _valid_entry(key: str, entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("path") == key
        and entry.get("kind") in ("input", "output")
        and isinstance(entry.get("sources"), list)
        and all(isinstance(source, str) for source in entry["sources"])
        and isinstance(entry.get("version"), int)
        and not isinstance(entry.get("version"), bool)
        and entry.get("status") in STATUSES
        and isinstance(entry.get("registered_at"), str)
        and isinstance(entry.get("updated_at"), str)
    )


def _quarantine_corrupt() -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    try:
        REGISTRY_FILE.replace(REGISTRY_FILE.with_name(f"assets.json.corrupt-{stamp}"))
    except OSError:
        pass


def load() -> dict[str, Any]:
    """Load the registry document; corrupt files and entries are tolerated."""
    with _lock:
        if not REGISTRY_FILE.is_file():
            return _empty()
        try:
            data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning(
                "asset registry unreadable (%s); quarantining and starting fresh", exc
            )
            _quarantine_corrupt()
            return _empty()
        if not isinstance(data, dict) or not isinstance(data.get("assets"), dict):
            log.warning("asset registry has unexpected shape; quarantining and starting fresh")
            _quarantine_corrupt()
            return _empty()
        raw_assets: dict[str, Any] = data["assets"]
        assets = {key: entry for key, entry in raw_assets.items() if _valid_entry(key, entry)}
        dropped = len(raw_assets) - len(assets)
        if dropped:
            log.warning(
                "asset registry: skipped %d malformed entr%s",
                dropped,
                "y" if dropped == 1 else "ies",
            )
        return {"version": REGISTRY_FORMAT_VERSION, "assets": assets}


def save(data: dict[str, Any]) -> None:
    """Persist *data* atomically (temp file + replace) under the lock."""
    with _lock:
        REGISTRY_DIR.mkdir(parents=True, exist_ok=True)
        tmp = REGISTRY_FILE.with_name(REGISTRY_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, REGISTRY_FILE)


def live_status(entry: dict[str, Any]) -> str:
    """Stored status, or "missing" when an "ok" entry's file is gone."""
    if entry.get("status") != "ok":
        return str(entry.get("status"))
    return "ok" if _abs(entry["path"]).is_file() else "missing"


def _view(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "path": entry["path"],
        "kind": entry["kind"],
        "version": entry["version"],
        "status": live_status(entry),
        "sources": list(entry.get("sources", [])),
        "tool": entry.get("tool"),
        "notes": entry.get("notes", ""),
        "renamed_from": entry.get("renamed_from"),
        "registered_at": entry["registered_at"],
        "updated_at": entry["updated_at"],
    }


def register(
    path: Path,
    *,
    sources: list[Path],
    notes: str = "",
    tool: str | None = None,
) -> dict[str, Any]:
    """Register (or re-register) *path*; re-registration bumps the version.

    *path* and every entry of *sources* must already be validated by the
    caller (``project.resolve_chain_input``). *tool* names the producing tool
    (auto-registration records it; manual ``register_asset`` leaves it None).
    Returns the stored entry view.
    """
    key = rel_path(path)
    source_rels = [rel_path(source) for source in sources]
    with _lock:
        data = load()
        assets: dict[str, Any] = data["assets"]
        now = _now()
        existing = assets.get(key)
        if existing is not None:
            existing["sources"] = source_rels
            existing["notes"] = notes
            if tool is not None:
                existing["tool"] = tool
            existing["status"] = "ok"
            existing["updated_at"] = now
            existing["version"] = int(existing.get("version", 1)) + 1
            entry = existing
        else:
            entry = _new_entry(path, sources=source_rels, notes=notes, tool=tool)
            assets[key] = entry
        save(data)
        return _view(entry)


def register_render(
    out_path: Path,
    sources: list[Path],
    *,
    tool: str,
    notes: str = "",
) -> None:
    """Best-effort auto-registration of a render and its lineage (D-020).

    Ensures every source is registered as an original (an existing entry is
    left untouched — no version bump), then registers the output with *tool*
    recorded. Never raises: a registry problem must not fail a successful
    render (advisory, D-019/D-020).
    """
    try:
        source_rels = [rel_path(source) for source in sources]
        with _lock:
            data = load()
            assets: dict[str, Any] = data["assets"]
            for rel in source_rels:
                if rel not in assets:
                    assets[rel] = _new_entry(
                        project.PROJECT_ROOT / rel, sources=[], notes="", tool=None
                    )
            out_key = rel_path(out_path)
            existing = assets.get(out_key)
            if existing is not None:
                existing["sources"] = source_rels
                existing["tool"] = tool
                existing["notes"] = notes
                existing["status"] = "ok"
                existing["updated_at"] = _now()
                existing["version"] = int(existing.get("version", 1)) + 1
            else:
                assets[out_key] = _new_entry(
                    out_path, sources=source_rels, notes=notes, tool=tool
                )
            save(data)
    except Exception:
        log.exception(
            "asset auto-registration failed for %s (render unaffected)", out_path
        )


def mark_renamed(old_rel: str, new_rel: str) -> bool:
    """Move the entry for *old_rel* to *new_rel*; False when unregistered."""
    with _lock:
        data = load()
        assets: dict[str, Any] = data["assets"]
        entry = assets.pop(old_rel, None)
        if entry is None:
            return False
        entry["path"] = new_rel
        entry["renamed_from"] = old_rel
        entry["updated_at"] = _now()
        assets[new_rel] = entry
        save(data)
        return True


def mark_deleted(rel: str) -> bool:
    """Mark the entry for *rel* deleted (entry kept for history); False if absent."""
    with _lock:
        data = load()
        entry = data["assets"].get(rel)
        if entry is None:
            return False
        entry["status"] = "deleted"
        entry["updated_at"] = _now()
        save(data)
        return True


def get(rel: str) -> dict[str, Any] | None:
    """Return the entry view for *rel*, or None when not registered."""
    with _lock:
        entry = load()["assets"].get(rel)
        return _view(entry) if entry is not None else None


def list_assets(*, kind: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    """All entries (views) sorted by path, optionally filtered by kind/status.

    *status* compares against the live status ("missing" included).
    """
    with _lock:
        assets = load()["assets"]
    items: list[dict[str, Any]] = []
    for entry in assets.values():
        live = live_status(entry)
        if kind is not None and entry["kind"] != kind:
            continue
        if status is not None and live != status:
            continue
        items.append(_view(entry))
    items.sort(key=lambda item: item["path"])
    return items


def history(rel: str) -> list[dict[str, Any]]:
    """Lineage chain for *rel*: the entry first, then its sources transitively.

    Breadth-first over the ``sources`` graph with a cycle guard. Sources that
    are not registered appear as stubs (``registered: false``). Raises
    :class:`RegistryError` when *rel* itself is not registered.
    """
    with _lock:
        assets = load()["assets"]
    if rel not in assets:
        raise RegistryError(f"no asset registered for {rel!r}; use register_asset first")
    chain: list[dict[str, Any]] = []
    seen: set[str] = {rel}
    queue: list[str] = [rel]
    while queue:
        current = queue.pop(0)
        entry = assets.get(current)
        if entry is None:
            chain.append({"path": current, "registered": False, "status": "unknown"})
            continue
        view = _view(entry)
        view["registered"] = True
        chain.append(view)
        for source in entry.get("sources", []):
            if source not in seen:
                seen.add(source)
                queue.append(source)
    return chain
