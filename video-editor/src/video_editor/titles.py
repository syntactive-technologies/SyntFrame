"""Titles of a timeline project: text shown on top of the clips.

A title is stored with the settings that were given; the others follow from its
style. Sizes are fractions of the frame, so a title does not depend on the
resolution of the render, or on the clips below it.
"""

from __future__ import annotations

import math
from typing import Any

from .layout import POSITIONS

# size: height of the letters' line as a fraction of the shorter frame side.
# background: colour of the box behind the text, or "none".
STYLES: dict[str, dict[str, Any]] = {
    "title": {
        "position": "center", "size": 0.12, "color": "white",
        "background": "none", "animation": "fade",
    },
    "lower_third": {
        "position": "bottom-left", "size": 0.06, "color": "white",
        "background": "#000000B0", "animation": "slide",
    },
}
ANIMATIONS = ("fade", "slide", "none")
MAX_TEXT = 200
SECONDS = 4  # on screen by default
_TEXTS = ("color", "background", "font")
_KEYS = {"id", "text", "subtitle", "start_frame", "duration_frames", "style",
         "position", "size", "animation", *_TEXTS}


def _check(title: Any) -> None:
    """Raise ValueError when *title* is not a valid stored title."""
    if not isinstance(title, dict) or not isinstance(title.get("id"), str):
        raise ValueError("title entry has no usable 'id'")
    unknown = set(title) - _KEYS
    if unknown:
        raise ValueError(f"unknown field(s) {', '.join(sorted(unknown))}")
    for name in ("text", "subtitle"):
        value = title.get(name, "" if name == "subtitle" else None)
        if not isinstance(value, str) or (name == "text" and not value.strip()):
            raise ValueError(f"{name} must be a non-empty string, got {value!r}")
        if len(value) > MAX_TEXT:
            raise ValueError(
                f"{name} can have at most {MAX_TEXT} characters, got {len(value)}"
            )
    for name, low in (("start_frame", 0), ("duration_frames", 1)):
        value = title.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < low:
            raise ValueError(f"{name} must be an integer >= {low}, got {value!r}")
    for name, allowed in (
        ("style", STYLES), ("position", POSITIONS), ("animation", ANIMATIONS),
    ):
        if (name in title or name == "style") and title.get(name) not in allowed:
            raise ValueError(
                f"{name} must be one of {', '.join(allowed)}, got {title.get(name)!r}"
            )
    size = title.get("size", 0.1)
    if (
        isinstance(size, bool)
        or not isinstance(size, (int, float))
        or not math.isfinite(size)
        or not 0.02 <= size <= 0.5
    ):
        raise ValueError(f"size must be a number from 0.02 to 0.5, got {size!r}")
    for name in _TEXTS:
        if name in title and (
            not isinstance(title[name], str) or not title[name].strip()
        ):
            raise ValueError(f"{name} must be a non-empty string, got {title[name]!r}")


def check(title: Any) -> str | None:
    """What is wrong with a stored title, or None."""
    try:
        _check(title)
    except (ValueError, TypeError) as exc:
        return str(exc)
    return None


def merge(current: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Apply the given *changes* (None means unchanged) to a title.

    Raises ValueError when the result is not valid.
    """
    title = {**current, **{k: v for k, v in changes.items() if v is not None}}
    if title.get("subtitle") == "":
        del title["subtitle"]
    _check(title)
    return title


def resolve(title: dict[str, Any]) -> dict[str, Any]:
    """*title* with the settings of its style filled in."""
    return {"subtitle": "", "font": None, **STYLES[title["style"]], **title}
