"""Place a timeline clip in part of the frame.

A layout is stored on the clip with sizes as fractions of the frame, so it does
not depend on the resolution of the render.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# Name -> where the clip sits in the free space, from 0 (left, top) to 1.
POSITIONS = {
    "top-left": (0.0, 0.0),
    "top": (0.5, 0.0),
    "top-right": (1.0, 0.0),
    "left": (0.0, 0.5),
    "center": (0.5, 0.5),
    "right": (1.0, 0.5),
    "bottom-left": (0.0, 1.0),
    "bottom": (0.5, 1.0),
    "bottom-right": (1.0, 1.0),
}
FITS = ("contain", "cover")

DEFAULT = {
    "position": "center",
    "x": None,
    "y": None,
    "width": 1.0,
    "height": None,
    "margin": 0.0,
    "fit": "contain",
    "opacity": 1.0,
}
# What a clip gets when it is first moved to a corner.
_CORNER = {"width": 0.3, "margin": 0.02}


@dataclass(frozen=True)
class Box:
    """Pixels: the picture's size and place, and its size before cropping."""

    x: int
    y: int
    width: int
    height: int
    cover: bool


def _check(layout: Any) -> None:
    """Raise ValueError when *layout* is not a valid stored layout."""
    if not isinstance(layout, dict) or set(layout) != set(DEFAULT):
        raise ValueError(f"invalid layout {layout!r}")
    if layout["fit"] not in FITS:
        raise ValueError(f"fit must be one of {', '.join(FITS)}, got {layout['fit']!r}")
    if (layout["x"] is None) != (layout["y"] is None):
        raise ValueError("x and y must be given together")
    if layout["x"] is None and layout["position"] not in POSITIONS:
        raise ValueError(
            f"position must be one of {', '.join(POSITIONS)}, "
            f"got {layout['position']!r}"
        )
    for name, low, high in (
        ("x", 0, 1), ("y", 0, 1), ("width", 0.01, 1), ("height", 0.01, 1),
        ("margin", 0, 0.4), ("opacity", 0, 1),
    ):
        value = layout[name]
        if value is None and name in ("x", "y", "height"):
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not low <= value <= high
        ):
            raise ValueError(
                f"{name} must be a number from {low} to {high}, got {value!r}"
            )
    if layout["fit"] == "cover" and layout["height"] is None:
        raise ValueError("fit 'cover' needs a height as well as a width")


def check(layout: Any) -> str | None:
    """What is wrong with a stored layout, or None."""
    try:
        _check(layout)
    except ValueError as exc:
        return str(exc)
    return None


def merge(current: dict[str, Any] | None, changes: dict[str, Any]) -> dict[str, Any]:
    """Apply the given *changes* (None means unchanged) to a stored layout.

    Raises ValueError when the result is not valid.
    """
    changes = {name: value for name, value in changes.items() if value is not None}
    if "position" in changes and ("x" in changes or "y" in changes):
        raise ValueError("give either position or x and y, not both")
    layout = dict(DEFAULT if current is None else current)
    if current is None and str(changes.get("position")).count("-"):
        layout.update(_CORNER)
    if "position" in changes:
        layout.update(x=None, y=None)
    elif "x" in changes or "y" in changes:
        layout["position"] = None
    layout.update(changes)
    _check(layout)
    return layout


def _even(value: float) -> int:
    # Colour is stored for blocks of 2x2 pixels.
    return max(2 * round(value / 2), 2)


def place(
    layout: dict[str, Any] | None, *, source: tuple[int, int], canvas: tuple[int, int]
) -> Box:
    """Where a picture of size *source* goes on the *canvas*.

    Without a layout it fills the frame as far as its shape allows. The result
    is always inside the frame.
    """
    layout = DEFAULT if layout is None else layout
    (width, height), (canvas_width, canvas_height) = source, canvas
    margin = layout["margin"] * canvas_width
    free_width = max(canvas_width - 2 * margin, 2)
    free_height = max(canvas_height - 2 * margin, 2)
    box_width = min(layout["width"] * canvas_width, free_width)
    box_height = free_height
    if layout["height"] is not None:
        box_height = min(layout["height"] * canvas_height, free_height)
    cover = layout["fit"] == "cover"
    if cover:
        picture = (box_width, box_height)
    else:
        scale = min(box_width / width, box_height / height)
        picture = (width * scale, height * scale)
    if layout["height"] is None:
        box_width, box_height = picture
    picture_width = min(_even(picture[0]), canvas_width)
    picture_height = min(_even(picture[1]), canvas_height)

    if layout["x"] is not None:
        left, top = layout["x"] * canvas_width, layout["y"] * canvas_height
    else:
        across, down = POSITIONS[layout["position"]]
        left = margin + across * (free_width - box_width)
        top = margin + down * (free_height - box_height)
    # The picture is centred when its box has another shape.
    left += (box_width - picture_width) / 2
    top += (box_height - picture_height) / 2

    def inside(value: float, limit: int) -> int:
        return min(max(2 * round(value / 2), 0), limit)

    return Box(
        x=inside(left, canvas_width - picture_width),
        y=inside(top, canvas_height - picture_height),
        width=picture_width,
        height=picture_height,
        cover=cover,
    )
