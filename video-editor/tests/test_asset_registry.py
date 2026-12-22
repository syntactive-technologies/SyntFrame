"""Asset registry tools and lineage (D-018): register_asset, list_assets,
get_asset_info, get_asset_history, plus the rename/delete registry hooks.

The conftest session fixture redirects the whole project tree — registry
included — into a private temp dir, so the real ``.registry/assets.json`` is
untouched. Fixtures are placeholder files — the registry never reads file
contents. Run:
    venv\\Scripts\\python.exe -m pytest tests\\test_asset_registry.py
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from video_editor import asset_registry, project

# Created by the rename hook test below; lives inside the isolated temp tree.
RENAME_TARGET = "ar_renamed.mp4"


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


@pytest.fixture(scope="session", autouse=True)
def clips(project_root: Path) -> dict[str, Path]:
    """Placeholder media files (the registry never reads file contents).

    Mirrors the original script's fixture loop: two footage clips plus the
    output files the registry checks reference. They live in the isolated
    project tree that conftest patches in.
    """
    footage = project_root / "input" / "footage"
    output = project_root / "output"
    made: dict[str, Path] = {}
    for name in ("ar_src.mp4", "ar_src2.mp4"):
        made[name] = footage / name
    for name in (
        "ar_render.mp4",
        "ar_final.mp4",
        "ar_rename_me.mp4",
        "ar_del_me.mp4",
        *(f"ar_conc_{i}.mp4" for i in range(6)),
    ):
        made[name] = output / name
    for path in made.values():
        path.write_bytes(b"x" * 8)
    return made


@pytest.fixture(scope="module", autouse=True)
def fresh_registry():
    """Give this module a private, empty registry — and clean it up after.

    Mirrors the original script, which redirected the registry to a fresh
    temp dir for the whole run and removed everything it created on exit.
    The flow tests below intentionally build on each other in definition
    order (version bumps, exact list counts, lineage chains), so registry
    state is only reset at the module boundary — never between tests.
    """

    def _reset() -> None:
        asset_registry.REGISTRY_FILE.unlink(missing_ok=True)
        for stale in asset_registry.REGISTRY_DIR.glob("assets.json.corrupt-*"):
            stale.unlink(missing_ok=True)

    _reset()
    yield
    _reset()


# --- register_asset ---------------------------------------------------------


def test_register_input_asset(call):
    out = call("register_asset", {"path": "input/footage/ar_src.mp4"})
    assert (
        out["path"] == "input/footage/ar_src.mp4"
        and out["kind"] == "input"
        and out["version"] == 1
        and out["sources"] == []
        and out["status"] == "ok"
    ), out


def test_register_output_with_sources(call):
    out = call(
        "register_asset",
        {
            "path": "output/ar_render.mp4",
            "sources": ["input/footage/ar_src.mp4"],
            "notes": "trimmed from ar_src",
        },
    )
    assert (
        out["kind"] == "output"
        and out["sources"] == ["input/footage/ar_src.mp4"]
        and out["notes"] == "trimmed from ar_src"
    ), out


def test_version_bump_on_reregister(call):
    out = call("register_asset", {"path": "input/footage/ar_src.mp4"})
    assert out["version"] == 2, out


def test_register_missing_source(call_error):
    msg = call_error(
        "register_asset",
        {
            "path": "input/footage/ar_src.mp4",
            "sources": ["input/footage/nope.mp4"],
        },
    )
    assert "not an existing file" in msg, msg


def test_register_traversal_rejected(call_error):
    msg_a = call_error("register_asset", {"path": "../outside.mp4"})
    msg_b = call_error("register_asset", {"path": "output/../../evil.mp4"})
    assert (
        "escapes the project root" in msg_a
        and "escapes the project root" in msg_b
    ), f"{msg_a} | {msg_b}"


def test_register_outside_roots_rejected(call_error):
    msg = call_error("register_asset", {"path": "input/notes.txt"})
    assert "asset paths must live inside" in msg, msg


def test_register_self_source(call_error):
    msg = call_error(
        "register_asset",
        {
            "path": "input/footage/ar_src.mp4",
            "sources": ["input/footage/ar_src.mp4"],
        },
    )
    assert "cannot list itself" in msg, msg


# --- list_assets ------------------------------------------------------------


def test_list_sort_and_counts(call):
    call("register_asset", {"path": "input/footage/ar_src2.mp4"})
    out = call("list_assets", {})
    paths = [item["path"] for item in out["assets"]]
    assert (
        out["count"] == 3
        and paths
        == [
            "input/footage/ar_src.mp4",
            "input/footage/ar_src2.mp4",
            "output/ar_render.mp4",
        ]
    ), out


def test_list_filter_kind_input(call):
    out = call("list_assets", {"kind": "input"})
    assert (
        out["count"] == 2
        and all(item["kind"] == "input" for item in out["assets"])
    ), out


def test_list_filter_kind_output(call):
    out = call("list_assets", {"kind": "output"})
    assert (
        out["count"] == 1
        and out["assets"][0]["path"] == "output/ar_render.mp4"
    ), out


def test_list_bad_kind(call_error):
    msg = call_error("list_assets", {"kind": "media"})
    assert "kind must be" in msg, msg


# --- get_asset_history: three-level chain -----------------------------------


def test_history_chain_three_levels(call):
    call(
        "register_asset",
        {
            "path": "output/ar_final.mp4",
            "sources": ["output/ar_render.mp4"],
            "notes": "composed over ar_render",
        },
    )
    out = call("get_asset_history", {"path": "output/ar_final.mp4"})
    chain = out["chain"]
    assert (
        out["path"] == "output/ar_final.mp4"
        and len(chain) == 3
        and [item["path"] for item in chain]
        == [
            "output/ar_final.mp4",
            "output/ar_render.mp4",
            "input/footage/ar_src.mp4",
        ]
        and all(item["registered"] for item in chain)
    ), out


# --- live "missing" status ---------------------------------------------------


def test_missing_status_live(call):
    (project.OUTPUT_DIR / "ar_render.mp4").unlink()  # removed externally
    out = call("get_asset_info", {"path": "output/ar_render.mp4"})
    history = call("get_asset_history", {"path": "output/ar_final.mp4"})
    mid = history["chain"][1]
    out_list = call("list_assets", {"status": "missing"})
    assert (
        out["status"] == "missing"
        and mid["status"] == "missing"
        and out_list["count"] == 1
        and out_list["assets"][0]["path"] == "output/ar_render.mp4"
    ), out


# --- unregistered lookups ----------------------------------------------------


def test_unregistered_tool_errors(call_error):
    msg_info = call_error("get_asset_info", {"path": "input/footage/never.mp4"})
    msg_history = call_error(
        "get_asset_history", {"path": "input/footage/never.mp4"}
    )
    assert (
        "no asset registered" in msg_info
        and "no asset registered" in msg_history
    ), f"{msg_info} | {msg_history}"


# --- concurrent registrations ------------------------------------------------


def test_concurrent_registers():
    def _reg(path: Path) -> dict[str, Any]:
        return asset_registry.register(path, sources=[])

    conc_paths = [project.OUTPUT_DIR / f"ar_conc_{i}.mp4" for i in range(6)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_reg, conc_paths))
    data = asset_registry.load()
    assert all(
        project.rel_of(p) in data["assets"] for p in conc_paths
    ), f"{len(data['assets'])} entries after 6 threads"


# --- rename hook -------------------------------------------------------------


def test_rename_hook_updates_registry(call, call_error):
    call("register_asset", {"path": "output/ar_rename_me.mp4"})
    (project.OUTPUT_DIR / RENAME_TARGET).unlink(missing_ok=True)
    call(
        "rename_output",
        {"name": "ar_rename_me.mp4", "new_name": RENAME_TARGET},
    )
    out = call("get_asset_info", {"path": "output/ar_renamed.mp4"})
    msg = call_error("get_asset_info", {"path": "output/ar_rename_me.mp4"})
    assert (
        out["renamed_from"] == "output/ar_rename_me.mp4"
        and out["kind"] == "output"
        and out["version"] == 1
        and "no asset registered" in msg
    ), out


# --- delete hook -------------------------------------------------------------


def test_delete_hook_marks_deleted(call):
    call("register_asset", {"path": "output/ar_del_me.mp4"})
    call("delete_output", {"name": "ar_del_me.mp4"})
    out = call("get_asset_info", {"path": "output/ar_del_me.mp4"})
    history = call("get_asset_history", {"path": "output/ar_del_me.mp4"})
    assert (
        out["status"] == "deleted"
        and len(history["chain"]) == 1
        and history["chain"][0]["registered"] is True
    ), out


# --- persistence round-trip ---------------------------------------------------


def test_persistence_roundtrip(call):
    call("register_asset", {"path": "input/footage/ar_src.mp4"})
    on_disk = json.loads(
        asset_registry.REGISTRY_FILE.read_text(encoding="utf-8")
    )
    fresh = asset_registry.load()
    assert (
        asset_registry.REGISTRY_FILE.is_file()
        and on_disk["version"] == 1
        and fresh["assets"]["input/footage/ar_src.mp4"]["version"] == 3
    ), on_disk


# --- history: unregistered source stub (hand-written registry) ---------------


def test_history_unregistered_source_stub():
    write_registry(
        {
            "output/ar_chain_a.mp4": entry(
                "output/ar_chain_a.mp4", sources=["output/ar_chain_b.mp4"]
            )
        }
    )
    chain = asset_registry.history("output/ar_chain_a.mp4")
    assert (
        len(chain) == 2
        and chain[0]["registered"] is True
        and chain[1]
        == {
            "path": "output/ar_chain_b.mp4",
            "registered": False,
            "status": "unknown",
        }
    ), chain


# --- history: cycle guard ----------------------------------------------------


def test_history_cycle_guard():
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
    assert (
        len(chain) == 2
        and [item["path"] for item in chain]
        == ["output/ar_cyc_a.mp4", "output/ar_cyc_b.mp4"]
    ), chain


# --- corrupt registry recovery (wipes registry state) -------------------------


def test_corrupt_registry_recovers():
    asset_registry.REGISTRY_FILE.write_text("{not json", encoding="utf-8")
    data = asset_registry.load()
    quarantined = list(asset_registry.REGISTRY_DIR.glob("assets.json.corrupt-*"))
    recovered = asset_registry.register(
        project.FOOTAGE_DIR / "ar_src.mp4", sources=[]
    )
    assert (
        data["assets"] == {}
        and len(quarantined) == 1
        and recovered["version"] == 1
    ), f"quarantined={[q.name for q in quarantined]}"


# --- malformed entries skipped individually ------------------------------------


def test_malformed_entry_skipped():
    write_registry(
        {
            "output/ar_good.mp4": entry("output/ar_good.mp4"),
            "output/ar_bad.mp4": entry("output/ar_bad.mp4", version="one"),
        }
    )
    data = asset_registry.load()
    assert list(data["assets"]) == ["output/ar_good.mp4"], list(data["assets"])
