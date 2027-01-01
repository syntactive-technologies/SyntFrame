"""Project root resolution and path containment (DECISIONS.md D-005).

All path validation for tool arguments goes through this module:

* relative arguments resolve against the project root;
* resolved paths must stay inside the project root (``..`` traversal and
  symlink/junction escapes are rejected because ``resolve()`` follows links);
* inputs must live inside ``input/footage/`` or ``input/resources/<category>/``;
* outputs are bare filenames created inside ``output/`` and never overwritten;
* registry/lineage asset paths (:func:`resolve_chain_input`) may additionally
  reference previous renders under ``output/`` (D-018).
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_PROJECT = "VIDEO_EDITOR_PROJECT"


def _find_root(module: Path) -> Path:
    """The project folder, for this module at *module* (D-029).

    The environment variable comes first. Next, a checkout of the repository
    uses its own ``video-editor/``. An installed package has no folder of its
    own that outlives an update, so it uses ``SyntFrame`` in the home folder.
    """
    chosen = os.environ.get(ENV_PROJECT, "").strip()
    if chosen:
        return Path(chosen).expanduser().resolve()
    source = module.resolve().parents  # <repo>/video-editor/src/video_editor/
    if len(source) > 3 and (source[3] / "run_server.py").is_file():
        return source[2]
    return (Path.home() / "SyntFrame").resolve()


PROJECT_ROOT: Path = _find_root(Path(__file__))

INPUT_DIR: Path = PROJECT_ROOT / "input"
FOOTAGE_DIR: Path = INPUT_DIR / "footage"
RESOURCES_DIR: Path = INPUT_DIR / "resources"
OUTPUT_DIR: Path = PROJECT_ROOT / "output"

RESOURCE_CATEGORIES: tuple[str, ...] = ("images", "audio", "fonts", "other")

# Directory tree the server guarantees at startup (startup self-check).
PROJECT_DIRS: tuple[Path, ...] = (
    FOOTAGE_DIR,
    RESOURCES_DIR,
    *(RESOURCES_DIR / category for category in RESOURCE_CATEGORIES),
    OUTPUT_DIR,
)


class PathSafetyError(Exception):
    """A requested path violates containment rules (D-005)."""


class OutputExistsError(Exception):
    """The target output file already exists; tools never overwrite (D-003)."""


def ensure_project_dirs() -> None:
    """Create the project directory tree if missing (startup self-check)."""
    for directory in PROJECT_DIRS:
        directory.mkdir(parents=True, exist_ok=True)


def _resolve_under_root(raw: str) -> Path:
    """Resolve *raw* (relative to the project root) and require root containment."""
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    try:
        resolved = candidate.resolve()
    except OSError as exc:  # invalid characters, resolution loop, ...
        raise PathSafetyError(f"cannot resolve path {raw!r}: {exc}") from exc
    if not resolved.is_relative_to(PROJECT_ROOT):
        raise PathSafetyError(f"path escapes the project root: {raw!r}")
    return resolved


def _input_roots() -> tuple[Path, ...]:
    return (FOOTAGE_DIR, *(RESOURCES_DIR / c for c in RESOURCE_CATEGORIES))


def _resolve_under_roots(
    raw: str,
    roots: tuple[Path, ...],
    *,
    must_exist: bool,
    allowed: str,
) -> Path:
    """Shared containment check for the input and chain-input resolvers.

    *raw* is resolved against the project root (D-005) and must stay inside
    one of *roots*; *allowed* is the human-readable root list used in the
    rejection message. ``must_exist`` additionally requires a regular file.
    """
    if not raw or not raw.strip():
        raise PathSafetyError("path must not be empty")
    resolved = _resolve_under_root(raw.strip())
    if not any(resolved.is_relative_to(root.resolve()) for root in roots):
        raise PathSafetyError(f"{allowed}: {raw!r}")
    if must_exist and not resolved.is_file():
        raise PathSafetyError(f"not an existing file: {raw!r}")
    return resolved


def rel_of(path: Path) -> str:
    """Project-relative POSIX string for a resolved path under the root."""
    return path.relative_to(PROJECT_ROOT).as_posix()


# Human-readable root lists for the rejection messages (kept verbatim so
# error text stays stable for existing consumers).
_INPUT_ALLOWED = (
    "input paths must live inside input/footage/ or "
    "input/resources/{images,audio,fonts,other}/"
)
_CHAIN_ALLOWED = (
    "asset paths must live inside input/footage/, "
    "input/resources/{images,audio,fonts,other}/, or output/"
)


def resolve_input_path(raw: str, *, must_exist: bool = True) -> Path:
    """Resolve an input media path inside ``input/`` (D-005).

    Relative paths resolve against the project root; the resolved real path
    must live under ``input/footage/`` or ``input/resources/<category>/``.
    Absolute paths are accepted only when they resolve inside those roots.
    """
    return _resolve_under_roots(
        raw, _input_roots(), must_exist=must_exist, allowed=_INPUT_ALLOWED
    )


def resolve_chain_input(raw: str, *, must_exist: bool = True) -> Path:
    """Resolve an asset path that may also be a previous render (D-018).

    Identical containment rules as :func:`resolve_input_path` (traversal and
    junction escapes rejected, absolute paths only inside the roots), but
    files under ``output/`` are accepted as well, so registry entries and
    lineage sources can reference prior renders. Media tools resolve their
    inputs through this function (via ``tools.common._resolve_input``), so
    edits chain onto earlier renders; ``resolve_input_path`` remains the
    strict input-only variant.
    """
    return _resolve_under_roots(
        raw,
        (*_input_roots(), OUTPUT_DIR),
        must_exist=must_exist,
        allowed=_CHAIN_ALLOWED,
    )


def resolve_output_name(raw: str) -> Path:
    """Validate an output file name and return ``output/<name>`` (D-003, D-005).

    The name must be a bare filename: no separators, no traversal, no drive
    letters, no null bytes. Renders are created inside ``output/`` only.
    """
    if raw is None:
        raise PathSafetyError("output_name must not be empty")
    name = raw.strip()
    if not name or name in (".", ".."):
        raise PathSafetyError("output_name must not be empty")
    if "\x00" in name:
        raise PathSafetyError("output_name contains a null byte")
    if any(sep in name for sep in ("/", "\\")):
        raise PathSafetyError(f"output_name must be a bare filename, got {raw!r}")
    if os.path.isabs(name) or (len(name) >= 2 and name[0].isalpha() and name[1] == ":"):
        raise PathSafetyError(f"output_name must not contain a drive or root, got {raw!r}")
    path = OUTPUT_DIR / name
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise PathSafetyError(f"cannot resolve output path {raw!r}: {exc}") from exc
    if not resolved.is_relative_to(OUTPUT_DIR.resolve()):
        raise PathSafetyError(f"output path escapes output/: {raw!r}")
    return path


def ensure_output_absent(path: Path) -> None:
    """Refuse to overwrite an existing output file (D-003)."""
    if path.exists():
        raise OutputExistsError(
            "output file already exists (not overwriting): "
            f"{path.relative_to(PROJECT_ROOT).as_posix()}"
        )
