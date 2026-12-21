"""Asset registry tools and lineage (D-018): register_asset, list_assets,
get_asset_info, get_asset_history, plus the rename/delete registry hooks.

The registry is redirected to a temp directory for the whole run (module
attributes are patched), so the real ``.registry/assets.json`` is untouched.
Fixtures are placeholder files — the registry never reads file contents.
Every test file is removed on exit. Run:
    venv\\Scripts\\python.exe tests\\test_asset_registry.py
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mcp.server.mcpserver.exceptions import ToolError

from video_editor import asset_registry, project
from video_editor.server import create_server

RESULTS: list[tuple[str, bool, str]] = []

# Fixture names (prefixed "ar_" = asset registry).
FOOTAGE_FIXTURES = ("ar_src.mp4", "ar_src2.mp4")
OUTPUT_FIXTURES = (
    "ar_render.mp4",
    "ar_final.mp4",
    "ar_rename_me.mp4",
    "ar_del_me.mp4",
    *(f"ar_conc_{i}.mp4" for i in range(6)),
)
# Created by the rename hook test, but cleaned up on exit like the rest.
RENAME_TARGET = "ar_renamed.mp4"


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def call(server, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Call *name* in-process and return its JSON payload."""
    result = asyncio.run(server.call_tool(name, args))
    if result.is_error:
        raise AssertionError(f"{name} reported an error: {result.content}")
    return json.loads(result.content[0].text)


def call_expect_error(server, name: str, args: dict[str, Any]) -> str:
    """Call *name* expecting an anticipated failure; return the message."""
    try:
        result = asyncio.run(server.call_tool(name, args))
    except ToolError as exc:
        return str(exc)
    if getattr(result, "is_error", False):
        return "\n".join(
            item.text
            for item in result.content
            if getattr(item, "type", "") == "text"
        )
    raise AssertionError(f"{name} unexpectedly succeeded: {result}")


def write_registry(entries: dict[str, dict[str, Any]]) -> None:
    """Overwrite the (patched) registry file with hand-written entries."""
    asset_registry.REGISTRY_FILE.write_text(
        json.dumps({"version": 1, "assets": entries}, indent=2), encoding="utf-8"
    )


def entry(key: str, **overrides: Any) -> dict[str, Any]:
    """A registry entry that passes ``_valid_entry`` validation."""
    base: dict[str, Any] = {
        "path": key,
        "kind": "output",
        "sources": [],
        "tool": None,
        "notes": "",
        "version": 1,
        "status": "ok",
        "renamed_from": None,
        "registered_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    base.update(overrides)
    return base


def main() -> int:
    server = create_server()
    created: list[Path] = []

    # Redirect the registry into a workspace-local temp dir for isolation
    # (kept inside the project root so sandboxed runs can write it).
    tmp_dir = project.PROJECT_ROOT / ".registry-test"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True)
    orig_dir = asset_registry.REGISTRY_DIR
    orig_file = asset_registry.REGISTRY_FILE
    asset_registry.REGISTRY_DIR = tmp_dir
    asset_registry.REGISTRY_FILE = tmp_dir / "assets.json"

    try:
        # --- fixtures (placeholder files; contents are never read) --------
        for name in FOOTAGE_FIXTURES:
            path = project.FOOTAGE_DIR / name
            path.write_bytes(b"x" * 8)
            created.append(path)
        for name in OUTPUT_FIXTURES:
            path = project.OUTPUT_DIR / name
            path.write_bytes(b"x" * 8)
            created.append(path)

        # --- register_asset -------------------------------------------------
        out = call(
            server, "register_asset", {"path": "input/footage/ar_src.mp4"}
        )
        record(
            "register_input_asset",
            out["path"] == "input/footage/ar_src.mp4"
            and out["kind"] == "input"
            and out["version"] == 1
            and out["sources"] == []
            and out["status"] == "ok",
            json.dumps(out),
        )

        out = call(
            server,
            "register_asset",
            {
                "path": "output/ar_render.mp4",
                "sources": ["input/footage/ar_src.mp4"],
                "notes": "trimmed from ar_src",
            },
        )
        record(
            "register_output_with_sources",
            out["kind"] == "output"
            and out["sources"] == ["input/footage/ar_src.mp4"]
            and out["notes"] == "trimmed from ar_src",
            json.dumps(out),
        )

        out = call(
            server, "register_asset", {"path": "input/footage/ar_src.mp4"}
        )
        record(
            "version_bump_on_reregister",
            out["version"] == 2,
            json.dumps(out),
        )

        msg = call_expect_error(
            server,
            "register_asset",
            {
                "path": "input/footage/ar_src.mp4",
                "sources": ["input/footage/nope.mp4"],
            },
        )
        record(
            "register_missing_source",
            "not an existing file" in msg,
            msg,
        )

        msg_a = call_expect_error(server, "register_asset", {"path": "../outside.mp4"})
        msg_b = call_expect_error(
            server, "register_asset", {"path": "output/../../evil.mp4"}
        )
        record(
            "register_traversal_rejected",
            "escapes the project root" in msg_a
            and "escapes the project root" in msg_b,
            f"{msg_a} | {msg_b}",
        )

        msg = call_expect_error(server, "register_asset", {"path": "input/notes.txt"})
        record(
            "register_outside_roots_rejected",
            "asset paths must live inside" in msg,
            msg,
        )

        msg = call_expect_error(
            server,
            "register_asset",
            {
                "path": "input/footage/ar_src.mp4",
                "sources": ["input/footage/ar_src.mp4"],
            },
        )
        record(
            "register_self_source",
            "cannot list itself" in msg,
            msg,
        )

        # --- list_assets ----------------------------------------------------
        call(server, "register_asset", {"path": "input/footage/ar_src2.mp4"})
        out = call(server, "list_assets", {})
        paths = [item["path"] for item in out["assets"]]
        record(
            "list_sort_and_counts",
            out["count"] == 3
            and paths
            == [
                "input/footage/ar_src.mp4",
                "input/footage/ar_src2.mp4",
                "output/ar_render.mp4",
            ],
            json.dumps(out),
        )
        out = call(server, "list_assets", {"kind": "input"})
        record(
            "list_filter_kind_input",
            out["count"] == 2
            and all(item["kind"] == "input" for item in out["assets"]),
            json.dumps(out),
        )
        out = call(server, "list_assets", {"kind": "output"})
        record(
            "list_filter_kind_output",
            out["count"] == 1
            and out["assets"][0]["path"] == "output/ar_render.mp4",
            json.dumps(out),
        )
        msg = call_expect_error(server, "list_assets", {"kind": "media"})
        record("list_bad_kind", "kind must be" in msg, msg)

        # --- get_asset_history: three-level chain ---------------------------
        call(
            server,
            "register_asset",
            {
                "path": "output/ar_final.mp4",
                "sources": ["output/ar_render.mp4"],
                "notes": "composed over ar_render",
            },
        )
        out = call(server, "get_asset_history", {"path": "output/ar_final.mp4"})
        chain = out["chain"]
        record(
            "history_chain_three_levels",
            out["path"] == "output/ar_final.mp4"
            and len(chain) == 3
            and [item["path"] for item in chain]
            == [
                "output/ar_final.mp4",
                "output/ar_render.mp4",
                "input/footage/ar_src.mp4",
            ]
            and all(item["registered"] for item in chain),
            json.dumps(out),
        )

        # --- live "missing" status ------------------------------------------
        (project.OUTPUT_DIR / "ar_render.mp4").unlink()  # removed externally
        out = call(server, "get_asset_info", {"path": "output/ar_render.mp4"})
        history = call(
            server, "get_asset_history", {"path": "output/ar_final.mp4"}
        )
        mid = history["chain"][1]
        out_list = call(server, "list_assets", {"status": "missing"})
        record(
            "missing_status_live",
            out["status"] == "missing"
            and mid["status"] == "missing"
            and out_list["count"] == 1
            and out_list["assets"][0]["path"] == "output/ar_render.mp4",
            json.dumps(out),
        )

        # --- unregistered lookups -------------------------------------------
        msg_info = call_expect_error(
            server, "get_asset_info", {"path": "input/footage/never.mp4"}
        )
        msg_history = call_expect_error(
            server, "get_asset_history", {"path": "input/footage/never.mp4"}
        )
        record(
            "unregistered_tool_errors",
            "no asset registered" in msg_info and "no asset registered" in msg_history,
            f"{msg_info} | {msg_history}",
        )

        # --- concurrent registrations ---------------------------------------
        def _reg(path: Path) -> dict[str, Any]:
            return asset_registry.register(path, sources=[])

        conc_paths = [project.OUTPUT_DIR / f"ar_conc_{i}.mp4" for i in range(6)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(_reg, conc_paths))
        data = asset_registry.load()
        record(
            "concurrent_registers",
            all(
                project.rel_of(p) in data["assets"] for p in conc_paths
            ),
            f"{len(data['assets'])} entries after 6 threads",
        )

        # --- rename hook -----------------------------------------------------
        call(server, "register_asset", {"path": "output/ar_rename_me.mp4"})
        (project.OUTPUT_DIR / RENAME_TARGET).unlink(missing_ok=True)
        call(
            server,
            "rename_output",
            {"name": "ar_rename_me.mp4", "new_name": RENAME_TARGET},
        )
        created.append(project.OUTPUT_DIR / RENAME_TARGET)
        out = call(server, "get_asset_info", {"path": "output/ar_renamed.mp4"})
        msg = call_expect_error(
            server, "get_asset_info", {"path": "output/ar_rename_me.mp4"}
        )
        record(
            "rename_hook_updates_registry",
            out["renamed_from"] == "output/ar_rename_me.mp4"
            and out["kind"] == "output"
            and out["version"] == 1
            and "no asset registered" in msg,
            json.dumps(out),
        )

        # --- delete hook ------------------------------------------------------
        call(server, "register_asset", {"path": "output/ar_del_me.mp4"})
        call(server, "delete_output", {"name": "ar_del_me.mp4"})
        out = call(server, "get_asset_info", {"path": "output/ar_del_me.mp4"})
        history = call(
            server, "get_asset_history", {"path": "output/ar_del_me.mp4"}
        )
        record(
            "delete_hook_marks_deleted",
            out["status"] == "deleted"
            and len(history["chain"]) == 1
            and history["chain"][0]["registered"] is True,
            json.dumps(out),
        )

        # --- persistence round-trip ------------------------------------------
        call(server, "register_asset", {"path": "input/footage/ar_src.mp4"})
        on_disk = json.loads(
            asset_registry.REGISTRY_FILE.read_text(encoding="utf-8")
        )
        fresh = asset_registry.load()
        record(
            "persistence_roundtrip",
            asset_registry.REGISTRY_FILE.is_file()
            and on_disk["version"] == 1
            and fresh["assets"]["input/footage/ar_src.mp4"]["version"] == 3,
            json.dumps(on_disk),
        )

        # --- history: unregistered source stub (hand-written registry) ------
        write_registry(
            {
                "output/ar_chain_a.mp4": entry(
                    "output/ar_chain_a.mp4", sources=["output/ar_chain_b.mp4"]
                )
            }
        )
        chain = asset_registry.history("output/ar_chain_a.mp4")
        record(
            "history_unregistered_source_stub",
            len(chain) == 2
            and chain[0]["registered"] is True
            and chain[1] == {
                "path": "output/ar_chain_b.mp4",
                "registered": False,
                "status": "unknown",
            },
            json.dumps(chain),
        )

        # --- history: cycle guard -------------------------------------------
        write_registry(
            {
                "output/ar_cyc_a.mp4": entry(
                    "output/ar_cyc_a.mp4", sources=["output/ar_cyc_b.mp4"]
                ),
                "output/ar_cyc_b.mp4": entry(
                    "output/ar_cyc_b.mp4", sources=["output/ar_cyc_a.mp4"]
                ),
            }
        )
        chain = asset_registry.history("output/ar_cyc_a.mp4")
        record(
            "history_cycle_guard",
            len(chain) == 2
            and [item["path"] for item in chain]
            == ["output/ar_cyc_a.mp4", "output/ar_cyc_b.mp4"],
            json.dumps(chain),
        )

        # --- corrupt registry recovery (last: wipes registry state) ----------
        asset_registry.REGISTRY_FILE.write_text("{not json", encoding="utf-8")
        data = asset_registry.load()
        quarantined = list(tmp_dir.glob("assets.json.corrupt-*"))
        recovered = asset_registry.register(
            project.FOOTAGE_DIR / "ar_src.mp4", sources=[]
        )
        record(
            "corrupt_registry_recovers",
            data["assets"] == {}
            and len(quarantined) == 1
            and recovered["version"] == 1,
            f"quarantined={[q.name for q in quarantined]}",
        )

        # --- malformed entries skipped individually ---------------------------
        write_registry(
            {
                "output/ar_good.mp4": entry("output/ar_good.mp4"),
                "output/ar_bad.mp4": entry("output/ar_bad.mp4", version="one"),
            }
        )
        data = asset_registry.load()
        record(
            "malformed_entry_skipped",
            list(data["assets"]) == ["output/ar_good.mp4"],
            json.dumps(list(data["assets"])),
        )
    finally:
        asset_registry.REGISTRY_DIR = orig_dir
        asset_registry.REGISTRY_FILE = orig_file
        for path in created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())