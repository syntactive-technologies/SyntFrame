"""Shared pytest fixtures for the video-editor test suite.

Isolation model
---------------
Every path resolver in the server reads module-level attributes of
:mod:`video_editor.project` (plus the two registry constants derived from
them) at call time. The session-scoped :func:`project_root` fixture therefore
redirects the whole project tree into a private temporary directory before any
test runs and restores the original attributes afterwards:

* ``project.PROJECT_ROOT``, ``INPUT_DIR``, ``FOOTAGE_DIR``, ``RESOURCES_DIR``,
  ``OUTPUT_DIR``, ``PROJECT_DIRS``
* ``asset_registry.REGISTRY_DIR``, ``asset_registry.REGISTRY_FILE``

The temporary tree mirrors what ``ensure_project_dirs()`` guarantees (footage,
resources with every category, output) plus a ``.registry/`` directory. Nothing
in the suite reads or writes the real ``input/``, ``output/``, ``projects/``
or ``.registry/`` directories.

Fixture media is generated on demand with FFmpeg into that tree via the
:func:`media` factory, so the suite never depends on checked-in media files.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

# The package lives in src/ and may not be installed: make it importable
# before anything imports video_editor (pytest imports this conftest first).
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from video_editor import asset_registry, project  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def project_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Redirect the project tree to a private temp dir for the whole session.

    Patches every path attribute the resolvers read at call time, creates the
    same directory tree ``ensure_project_dirs()`` guarantees, and restores the
    originals at teardown. Autouse: isolation is an invariant for every test,
    including ones that never touch media.
    """
    root = tmp_path_factory.mktemp("video-editor-project")
    input_dir = root / "input"
    footage_dir = input_dir / "footage"
    resources_dir = input_dir / "resources"
    output_dir = root / "output"
    registry_dir = root / ".registry"
    categories = tuple(resources_dir / c for c in project.RESOURCE_CATEGORIES)
    for directory in (footage_dir, resources_dir, *categories, output_dir, registry_dir):
        directory.mkdir(parents=True, exist_ok=True)

    patched: dict[tuple[Any, str], Any] = {
        (project, "PROJECT_ROOT"): root,
        (project, "INPUT_DIR"): input_dir,
        (project, "FOOTAGE_DIR"): footage_dir,
        (project, "RESOURCES_DIR"): resources_dir,
        (project, "OUTPUT_DIR"): output_dir,
        (project, "PROJECT_DIRS"): (footage_dir, resources_dir, *categories, output_dir),
        (asset_registry, "REGISTRY_DIR"): registry_dir,
        (asset_registry, "REGISTRY_FILE"): registry_dir / "assets.json",
    }
    originals = {(module, name): getattr(module, name) for module, name in patched}
    for (module, name), value in patched.items():
        setattr(module, name, value)
    try:
        yield root
    finally:
        for (module, name), value in originals.items():
            setattr(module, name, value)


def _dest_target(dest: str, name: str) -> Path:
    """Resolve ``dest/name`` inside the (patched) project tree."""
    roots = {
        "footage": project.FOOTAGE_DIR,
        "images": project.RESOURCES_DIR / "images",
        "audio": project.RESOURCES_DIR / "audio",
        "fonts": project.RESOURCES_DIR / "fonts",
        "other": project.RESOURCES_DIR / "other",
        "output": project.OUTPUT_DIR,
    }
    if dest not in roots:
        raise ValueError(f"unknown media destination {dest!r}")
    target = roots[dest] / name
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


class MediaFactory:
    """FFmpeg fixture factory writing into the isolated project tree."""

    def __init__(self, runner: Any) -> None:
        self._runner = runner

    def generate(
        self, args: list[str], *, dest: str, name: str, timeout: float = 120.0
    ) -> Path:
        """Run ``ffmpeg <args...> <dest/name>`` and return the target path.

        *args* is the recipe **without** the output path (the factory appends
        it, so fixtures can only ever land inside the isolated tree).
        Generation is skipped when the target already exists: fixtures are
        encoded once per session and tests must treat them as read-only
        inputs.
        """
        target = _dest_target(dest, name)
        if not target.exists():
            self._runner.run_ffmpeg([*args, str(target)], timeout=timeout)
        return target

    def write(self, dest: str, name: str, text: str) -> Path:
        """Write a small text file (captions, registry JSON, ...) into *dest*."""
        target = _dest_target(dest, name)
        target.write_text(text, encoding="utf-8")
        return target


@pytest.fixture(scope="session")
def media(project_root: Path) -> MediaFactory:
    """Factory for FFmpeg-generated fixture files (see :class:`MediaFactory`)."""
    from video_editor.media import ffmpeg as runner

    return MediaFactory(runner)


@pytest.fixture(scope="session")
def server(project_root: Path):
    """One in-process MCP server for the whole session.

    Created after the tree is redirected; ``create_server()`` only registers
    tool handlers and every tool resolves paths per call, so the instance is
    safe to share across tests.
    """
    from video_editor.server import create_server

    return create_server()


@pytest.fixture
def call(server):
    """Call a tool in-process and return its parsed JSON payload."""

    def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = asyncio.run(server.call_tool(name, args))
        if result.is_error:
            raise AssertionError(f"{name} reported an error: {result.content}")
        return json.loads(result.content[0].text)

    return _call


@pytest.fixture
def call_error(server):
    """Call a tool expecting an anticipated failure; return the error text.

    Handles both failure styles the SDK can produce: a :class:`ToolError`
    raised straight out of the call, and a result flagged ``is_error`` whose
    message is spread over its text content items.
    """

    def _call_error(name: str, args: dict[str, Any]) -> str:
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

    return _call_error
