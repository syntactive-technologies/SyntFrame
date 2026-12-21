"""End-to-end smoke test for the MCP server over streamable HTTP (M2/M3).

Spawns ``run_server.py --http`` on a loopback port chosen at runtime, drives
initialize + tools/list + live tool calls over streamable HTTP (D-007
agent-side testing), then shuts the server down. Server stderr is captured to
the pytest session temp tree (``smoke-server.log``) for diagnostics.

Unlike the in-process tests, the spawned server is a separate process that
uses the real project tree; every call below is read-only, so nothing is
written outside the session temp tree.

Run: pytest tests/test_smoke_http_server.py
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

# The repo root (parent of video-editor/) holds run_server.py, which inserts
# video-editor/src onto sys.path itself; tests/ sits two levels below it.
ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    """Bind port 0 and return the OS-assigned loopback port (then release it).

    Replaces the old fixed-port guard: with an ephemeral port a stale server
    can never silently take over the test.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_port(port: int, host: str = "127.0.0.1", timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(f"server did not open {host}:{port} within {timeout}s")


def _log_tail(path: Path, limit: int = 1500) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:]


@pytest.fixture(scope="session")
def http_server(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Spawn ``run_server.py --http`` on a free loopback port for the session.

    Yields the streamable-HTTP endpoint URL. Server stderr is captured under
    the pytest temp tree; on startup timeout the error carries the log tail
    for diagnostics (the old script printed it on failure).
    """
    port = _free_port()
    log_path = tmp_path_factory.mktemp("smoke") / "smoke-server.log"
    with open(log_path, "wb") as log_file:
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "run_server.py"), "--http", str(port)],
            stdout=subprocess.DEVNULL,
            stderr=log_file,
        )
    try:
        try:
            _wait_for_port(port)
        except RuntimeError:
            tail = _log_tail(log_path)
            raise RuntimeError(
                f"server did not start on port {port}; log tail:\n{tail or '(empty)'}"
            ) from None
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


async def _init_and_list_tools(url: str) -> None:
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            server_info = getattr(init, "serverInfo", None) or getattr(
                init, "server_info", None
            )
            name = getattr(server_info, "name", "?")
            assert name == "video-editor", name
            tools = await session.list_tools()
            names = [tool.name for tool in tools.tools]
            expected = {"list_input_files", "get_media_info", "get_project_status"}
            missing = expected - set(names)
            assert not missing, f"missing tools: {sorted(missing)}"


def test_initialize_and_tools_list(http_server) -> None:
    asyncio.run(_init_and_list_tools(http_server))


async def _live_calls(url: str) -> None:
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            status = await session.call_tool("get_project_status", {})
            assert not status.is_error, status.content
            assert "project_root" in status.content[0].text, status.content[0].text

            listing = await session.call_tool("list_input_files", {})
            assert not listing.is_error, listing.content


def test_live_tool_calls(http_server) -> None:
    asyncio.run(_live_calls(http_server))


async def _error_path(url: str) -> None:
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            bad = await session.call_tool("get_media_info", {"path": "../nope.mp4"})
            assert bad.is_error, "expected is_error=True for traversal path"
            bad_text = "".join(
                item.text
                for item in bad.content
                if getattr(item, "type", "") == "text"
            )
            assert "Error executing tool get_media_info" in bad_text, bad_text


def test_error_path_over_the_wire(http_server) -> None:
    asyncio.run(_error_path(http_server))
