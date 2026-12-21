"""End-to-end smoke test for the MCP server (M2/M3).

Spawns ``run_server.py --http`` on a loopback port, drives initialize +
tools/list + live tool calls over streamable HTTP (D-007 agent-side testing),
then shuts the server down. Server stderr is captured to
``.tmp/smoke-server.log`` for diagnostics.

Run: venv\\Scripts\\python.exe tests\\smoke_http_server.py [port]
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

DEFAULT_PORT = 8765


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    """True if nothing is listening on *port* (stale servers would mask this
    test: the spawned server fails to bind and the client silently drives the
    stale one instead)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex((host, port)) != 0


def wait_for_port(port: int, host: str = "127.0.0.1", timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(f"server did not open {host}:{port} within {timeout}s")


async def drive(port: int) -> None:
    url = f"http://127.0.0.1:{port}/mcp"
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            server_info = getattr(init, "serverInfo", None) or getattr(
                init, "server_info", None
            )
            name = getattr(server_info, "name", "?")
            version = getattr(server_info, "version", "?")
            print(f"initialized: server={name} v{version}")
            assert name == "video-editor", name
            tools = await session.list_tools()
            names = [tool.name for tool in tools.tools]
            print(f"tools/list ({len(names)}): {names}")
            expected = {"list_input_files", "get_media_info", "get_project_status"}
            missing = expected - set(names)
            assert not missing, f"missing tools: {sorted(missing)}"

            # Successful calls over the wire.
            status = await session.call_tool("get_project_status", {})
            assert not status.is_error, status.content
            assert "project_root" in status.content[0].text
            print("get_project_status OK")

            listing = await session.call_tool("list_input_files", {})
            assert not listing.is_error, listing.content
            print("list_input_files OK")

            # Anticipated failure over the wire: is_error=True with a message.
            bad = await session.call_tool("get_media_info", {"path": "../nope.mp4"})
            assert bad.is_error, "expected is_error=True for traversal path"
            bad_text = "".join(
                item.text
                for item in bad.content
                if getattr(item, "type", "") == "text"
            )
            assert "Error executing tool get_media_info" in bad_text, bad_text
            print("get_media_info error path OK")


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT
    if not port_free(port):
        print(
            f"SMOKE FAILED: port {port} is already in use; a stale server "
            "would silently take over this test. Stop it or pass a free port."
        )
        return 1
    log_dir = ROOT / ".tmp"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / "smoke-server.log"
    with open(log_path, "wb") as log_file:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "run_server.py"), "--http", str(port)],
            stdout=subprocess.DEVNULL,
            stderr=log_file,
        )
    try:
        wait_for_port(port)
        asyncio.run(drive(port))
        print("SMOKE OK")
        return 0
    except Exception as exc:  # noqa: BLE001 - test harness
        print(f"SMOKE FAILED: {type(exc).__name__}: {exc}")
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace")
            if tail.strip():
                print("--- server log tail ---")
                print(tail[-1500:])
        except OSError:
            pass
        return 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
