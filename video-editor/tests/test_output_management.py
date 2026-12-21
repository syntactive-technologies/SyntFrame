"""Output management tools: delete_output and rename_output (in-process).

No media fixtures needed — both tools operate on plain files inside
output/. Every test file is removed on exit. Run:
    venv\\Scripts\\python.exe tests\\test_output_management.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mcp.server.mcpserver.exceptions import ToolError

from video_editor import project
from video_editor.server import create_server

RESULTS: list[tuple[str, bool, str]] = []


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


def make_file(name: str, size: int = 64) -> Path:
    path = project.OUTPUT_DIR / name
    path.write_bytes(b"x" * size)
    return path


def main() -> int:
    server = create_server()
    created: list[Path] = []
    try:
        # --- rename_output -------------------------------------------------
        src = make_file("om_src.mp4")
        created += [src, project.OUTPUT_DIR / "om_dst.mp4"]
        out = call(
            server,
            "rename_output",
            {"name": "om_src.mp4", "new_name": "om_dst.mp4"},
        )
        dst = project.OUTPUT_DIR / "om_dst.mp4"
        record(
            "rename_basic",
            out
            == {
                "old_name": "om_src.mp4",
                "new_name": "om_dst.mp4",
                "path": "output/om_dst.mp4",
                "size_bytes": 64,
            }
            and dst.is_file()
            and not src.exists(),
            json.dumps(out),
        )

        msg = call_expect_error(
            server,
            "rename_output",
            {"name": "om_ghost.mp4", "new_name": "om_ghost2.mp4"},
        )
        record(
            "rename_missing_source",
            "not an existing file" in msg,
            msg[:120],
        )
        make_file("om_taken.mp4")
        created.append(project.OUTPUT_DIR / "om_taken.mp4")
        msg = call_expect_error(
            server,
            "rename_output",
            {"name": "om_dst.mp4", "new_name": "om_taken.mp4"},
        )
        record("rename_target_exists", "already exists" in msg, msg[:120])

        msg = call_expect_error(
            server,
            "rename_output",
            {"name": "om_dst.mp4", "new_name": "om_dst.mp4"},
        )
        record("rename_same_name", "same as the current name" in msg, msg[:120])

        for bad in ("../om_escape.mp4", "sub/om_nested.mp4"):
            msg = call_expect_error(
                server,
                "rename_output",
                {"name": "om_dst.mp4", "new_name": bad},
            )
            record(f"rename_bad_name[{bad}]", bool(msg), msg[:120])

        # --- delete_output -------------------------------------------------
        victim = make_file("om_victim.mp4", size=128)
        out = call(server, "delete_output", {"name": "om_victim.mp4"})
        record(
            "delete_basic",
            out
            == {
                "name": "om_victim.mp4",
                "path": "output/om_victim.mp4",
                "deleted_bytes": 128,
            }
            and not victim.exists(),
            json.dumps(out),
        )

        msg = call_expect_error(
            server, "delete_output", {"name": "om_missing.mp4"}
        )
        record("delete_missing", "not an existing file" in msg, msg[:120])

        for bad in ("../om_escape.mp4", "sub\\om_nested.mp4"):
            msg = call_expect_error(server, "delete_output", {"name": bad})
            record(f"delete_bad_name[{bad}]", bool(msg), msg[:120])
    finally:
        for path in created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())